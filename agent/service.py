"""UI-independent Agent service layer.

This module is the integration boundary for future MCP tools and external test
platforms. It delegates actual Agent work to the existing staged implementations
and owns only orchestration, job state, and artifact references.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar

from pydantic import BaseModel

from . import service_store as _service_store
from .action_codegen import render_playwright_test
from .action_models import (
    ActionPlan,
    CaptureOrderNumber,
    ClickMenuItem,
    ClickSidebarItem,
    ClickText,
    FillField,
    LoginWithFields,
)
from .action_schema import (
    action_plan_metadata,
    action_plan_to_json,
    normalize_runtime_action_plan,
    parse_action_plan_json,
    validate_final_action_plan,
)
from .browser_preflight import run_browser_preflight
from .browser_policy import browser_visibility_snapshot
from .case_definition_conflict import (
    CaseDefinitionConflictCheck,
    authoritative_case_definition_text,
    detect_case_definition_conflicts,
    format_case_definition_conflicts,
    prioritize_case_definition_instruction,
)
from .case_drafts import (
    ROUTE_COVERED_STATUS,
    load_suite_by_id,
    load_suite_draft,
    save_suite_draft,
    suite_dir_for,
    update_draft_status,
    update_route_fragment,
)
from .case_identity import normalize_instruction
# Compatibility symbol for older clients/tests.  The service deliberately
# never calls it; Agent-owned case persistence is disabled.
from .cases import save_case
from .context_budget import compact_text
from .failure_triage import (
    apply_unknown_failure_policy,
    normalized_failure_category,
    single_recovery_owner,
    triage_runner_failure as _base_triage_runner_failure,
)
from .healing import (
    build_immutable_expectation_manifest,
    build_healing_input,
    classify_healing_outcome,
    healing_attempt_evidence,
    healing_input_dict,
    healing_patch_fingerprint,
    patch_dicts,
    validate_immutable_manifest,
)
from .generator import _compatible_setup_action_dsl
from .runtime_capture_contract import (
    has_runtime_producer_candidate,
    requires_runtime_capture,
    runtime_capture_relationship_present,
)
from .mcp_client import playwright_mcp_session
from .planner import recovery_plan_markdown_from_context
from .planner_setup import execute_planner_setup_action_dsl
from .platform_mcp import PlatformGateway, PlatformHTTPGateway, PlatformMCPGateway
from .platform_generation_context import (
    build_platform_prerequisite_bundle,
    render_platform_generation_context,
)
from .platform_resolver import PlatformTarget, resolve_platform_target
from .platform_source import to_platform_playwright_source
from .orchestrator import (
    is_model_provider_failure_text,
    run_architect_agent,
    run_generator_agent,
    run_healer_agent,
    run_planner_agent,
    run_runner_agent,
)
from .api_document_parser import parse_api_document
from .api_generator import validate_karate_feature_source
from .api_models import ApiPlanResult
from .route_assets import (
    AGENT_ROUTE_ASSET_REUSE_ENABLED,
    RouteNodeAsset,
    asset_path_for,
    compose_asset_action_dsl,
    compose_asset_context_markdown,
    compose_asset_plan_markdown,
    expand_route_asset_chain,
    mark_route_assets_used,
    mark_route_asset_validation_failed,
    mark_route_asset_validation_passed,
    match_route_assets as match_route_asset_records,
    promote_route_fragment_to_asset,
    render_asset_generated_code,
    route_asset_chain_auth_conflict,
    route_asset_chain_health_issue,
    route_asset_chain_intent_conflict,
    route_asset_chain_url_conflict,
    route_asset_auth_strategies,
    instruction_auth_strategies,
    route_asset_library_snapshot,
    route_asset_ids_for_draft,
    route_asset_ids_for_route,
    save_route_asset as persist_route_asset,
    write_route_asset_library_index,
)
from .runner import (
    GENERATED_TEST_DIR,
    TEST_RESULTS_DIR,
    _safe_spec_name,
    runtime_credentials_from_action_dsl,
    target_http_failure_details,
    target_http_failure_message_zh,
    target_http_failure_summary_zh,
    validate_generated_code_for_runner,
)
from .runtime_credentials import (
    effective_runtime_credentials,
    runtime_execution_guard,
    scoped_runtime_credentials,
)
from .run_artifacts import RUNS_DIR, save_run_artifact
from .repair_memory import (
    build_repair_episode_export,
    code_hash,
)
from .search_contract import (
    recovery_behavior_fingerprint,
    recovery_progress_fingerprint,
    recovery_requires_interaction_progress,
    search_result_selection_stalled,
    search_selection_failure_triage,
)
from .safety import redact_sensitive_text
from .strategy_agents import (
    APIFailureAnalysisStrategy,
    APIPlanningStrategy,
    FailureAnalyzer,
    Generator,
    KarateGenerationStrategy,
    Planner,
    UIFailureAnalysisStrategy,
)
from .schemas import (
    AgentRunReport,
    FailureTriageResult,
    GeneratedTestResult,
    HealerRunResult,
    HarnessTimelineEvent,
    HealingInput,
    HealingOutcome,
    PlannerRunResult,
    RepairAttempt,
    RouteCheckpoint,
    RouteFragment,
    RunnerResult,
    TestCaseDraft,
    TestArchitectResult,
    TestSuiteDraft,
    TestTask,
)
from .service_schemas import (
    ApiAutoRequest,
    ApiDocumentParserRequest,
    ApiFailureAnalyzerRequest,
    ApiPlannerRequest,
    ArchitectRequest,
    CaseState,
    FullAgentContinueRequest,
    FullAgentRunRequest,
    GeneratorRequest,
    HealerRequest,
    JobStartResponse,
    JobState,
    KarateGeneratorRequest,
    PlannerRequest,
    PlatformBatchRunRequest,
    RecoveryDossier,
    RouteAssetSaveRequest,
    RouteAssetArtifactsRequest,
    RouteAssetArtifactsResponse,
    RunReport,
    RunnerRequest,
    SaveGeneratedCodeRequest,
    SavePlanRequest,
    ServiceEvent,
    SuiteApprovalRequest,
    SuiteItemPatchRequest,
    SuiteRunRequest,
    SuiteUpdateRequest,
)
from .service_store import (
    event,
    harness_event,
    load_case_state,
    load_job_state,
    new_job_id,
    now_iso,
    read_json,
    recover_interrupted_jobs,
    resolve_case_id,
    save_case_state,
    save_job_state,
)


T = TypeVar("T")
SERVICE_SOURCE_MTIME = Path(__file__).stat().st_mtime
DEFAULT_AUTO_RECOVERY_MAX_CYCLES = 50
MAX_AUTO_RECOVERY_MAX_CYCLES = 50
# Success-first recovery is intentionally generous, but remains bounded by a
# caller-configurable candidate budget and total elapsed-time deadline.  This
# is a safety ceiling, not the old "Candidate #3 means failure" policy.
MAX_FULL_AUTO_RUNNER_CANDIDATES = 50
DEFAULT_RECOVERY_MAX_PROPOSALS_PER_FAILURE = 20
MAX_RECOVERY_MAX_PROPOSALS_PER_FAILURE = 20


class JobCancelledError(RuntimeError):
    """Internal control-flow signal for a user-requested Agent job cancellation."""



async def _await_with_job_cancellation(
    coro: Awaitable[T],
    cancel_event: threading.Event | None,
) -> T:
    task = asyncio.ensure_future(coro)
    try:
        while not task.done():
            if cancel_event is not None and cancel_event.is_set():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                raise JobCancelledError("Agent job cancellation requested.")
            await asyncio.sleep(0.1)
        return await task
    finally:
        if not task.done():
            task.cancel()


def _run_async(
    coro: Awaitable[T],
    *,
    cancel_event: threading.Event | None = None,
) -> T:
    wrapped = _await_with_job_cancellation(coro, cancel_event)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(wrapped)

    if loop.is_running():
        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(lambda: asyncio.run(wrapped)).result()
    return loop.run_until_complete(wrapped)

def _model_to_dict(value: BaseModel | dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    return value.model_dump()


def _failure_context_from_runner(result: RunnerResult, *, run_dir: str = "") -> str:
    if not run_dir and result.report_path:
        report_parent = Path(result.report_path).parent
        if report_parent.is_dir():
            run_dir = str(report_parent)
    parts = [
        f"Runner success: {result.success}",
        f"Runner exit code: {result.exit_code}",
        "",
        "Runner summary:",
        result.summary,
    ]
    if run_dir:
        parts.extend(["", "Runner artifact directory:", run_dir])
    if result.error:
        parts.extend(["", "Runner error:", result.error])
    if result.stdout:
        parts.extend(["", "Runner stdout tail:", result.stdout[-20000:]])
    if result.stderr:
        parts.extend(["", "Runner stderr tail:", result.stderr[-20000:]])
    if result.failure_diagnostics:
        parts.extend(
            [
                "",
                "Runner structured failure diagnostics:",
                json.dumps(
                    [diagnostic.model_dump(exclude_none=True) for diagnostic in result.failure_diagnostics],
                    ensure_ascii=False,
                    indent=2,
                ),
            ]
        )
    if result.active_page_contexts:
        parts.extend(
            [
                "",
                "Runner activePage contexts:",
                json.dumps(result.active_page_contexts[-3:], ensure_ascii=False, indent=2),
            ]
        )
    for snapshot_path in result.page_snapshot_paths[-2:]:
        resolved_snapshot_path = Path(snapshot_path)
        if not resolved_snapshot_path.is_absolute() and run_dir:
            resolved_snapshot_path = Path(run_dir) / resolved_snapshot_path
        try:
            snapshot_text = resolved_snapshot_path.read_text(encoding="utf-8", errors="replace")
        except (OSError, TypeError):
            continue
        if snapshot_text.strip():
            parts.extend(
                [
                    "",
                    f"Runner activePage snapshot {snapshot_path}:",
                    redact_sensitive_text(snapshot_text[-16000:]),
                ]
            )
    for index, text in enumerate(result.error_context_texts[:3], start=1):
        parts.extend(["", f"Playwright error context {index}:", text[:20000]])
    return "\n".join(parts).strip()


def triage_runner_failure(
    result: RunnerResult,
    *,
    generated_code: str = "",
    action_dsl: str = "",
    approved_plan: str = "",
    failure_context: str = "",
    unknown_failure_policy: str | None = None,
):
    triage = FailureAnalyzer(UIFailureAnalysisStrategy(_base_triage_runner_failure)).analyze(
        result=result,
        generated_code=generated_code,
        action_dsl=action_dsl,
        approved_plan=approved_plan,
        failure_context=failure_context,
    )
    evidence = failure_context or _failure_context_from_runner(result)
    if search_result_selection_stalled(evidence):
        triage = search_selection_failure_triage(evidence)
    if unknown_failure_policy in {"stop", "single_diagnostic_heal"}:
        triage = apply_unknown_failure_policy(triage, unknown_failure_policy)
    return triage


def _single_recovery_owner(triage: FailureTriageResult | None) -> str:
    """Return the only Agent allowed to own the next recovery decision."""

    if triage is None:
        return "stop"
    return single_recovery_owner(
        category=triage.category,
        recommended_owner=triage.recommended_owner,
        should_rerun_planner=triage.should_rerun_planner,
        should_rerun_generator=triage.should_rerun_generator,
        is_environment_blocker=triage.is_environment_blocker,
    )


def _runner_failure_type(result: RunnerResult, triage: FailureTriageResult | None) -> str:
    for diagnostic in result.failure_diagnostics:
        failure_type = str(diagnostic.failure_type or "").strip().upper()
        if failure_type:
            return failure_type
    return str(triage.category if triage is not None else "unknown").strip().lower() or "unknown"


def _healer_candidate_gate_error(
    result: HealerRunResult,
    *,
    immutable_manifest: Any,
    requirement: str,
    action_dsl: str,
    approved_plan: str,
) -> str | None:
    """Apply the final executable-candidate gate to every Healer entrypoint.

    ``finalize_healer_result`` can only compare a candidate against a structured
    ``HealingInput``.  Staged/manual Healer calls are allowed to omit that
    input, so the service boundary must still enforce the same Manifest, DSL,
    and Runner static checks before exposing the candidate as a repair result.
    """

    if not result.success or not result.healed_code.strip():
        return None

    candidate_dsl = result.healed_action_dsl or action_dsl
    manifest_error = validate_immutable_manifest(
        immutable_manifest,
        requirement=requirement,
        candidate_dsl=candidate_dsl,
        candidate_code=result.healed_code,
    )
    if manifest_error:
        return "IMMUTABLE_INTENT_VALIDATION_REJECTED: " + manifest_error

    if candidate_dsl.strip():
        try:
            dsl_issues = validate_final_action_plan(parse_action_plan_json(candidate_dsl))
        except ValueError as exc:
            dsl_issues = [str(exc)]
        if dsl_issues:
            return "FINAL_DSL_VALIDATION_REJECTED: " + " ".join(dsl_issues)

    static_error = validate_generated_code_for_runner(
        result.healed_code,
        check_runtime_env=False,
        business_context=(requirement or "") + "\n" + (approved_plan or ""),
    )
    if static_error:
        return "FINAL_TS_VALIDATION_REJECTED: " + static_error
    return None


def _recovery_code_fingerprint(code: str) -> str:
    normalized = re.sub(r"\s+", " ", code or "").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _recovery_failure_fingerprint(result: RunnerResult) -> str:
    parts = [result.error or "", result.summary or ""]
    for diagnostic in result.failure_diagnostics:
        # Structured diagnostics often carry the only reliable delta between
        # two otherwise generic Playwright timeout summaries.  Keep volatile
        # artifact paths out of the key, but include live target/page/candidate
        # evidence so a changed failure can select a new strategy while an
        # unchanged failure cannot mechanically retry the same behavior.
        parts.append(
            json.dumps(
                {
                    "failure_type": diagnostic.failure_type,
                    "failure_stage": diagnostic.failure_stage,
                    "message": diagnostic.message,
                    "semantic_target": diagnostic.semantic_target,
                    "selected_candidate": diagnostic.selected_candidate,
                    "best_candidate": diagnostic.best_candidate,
                    "candidate_count": diagnostic.candidate_count,
                    "logical_candidate_count": diagnostic.logical_candidate_count,
                    "visible_count": diagnostic.visible_count,
                    "recommended_repair": diagnostic.recommended_repair,
                    "current_url": diagnostic.current_url,
                    "page_title": diagnostic.page_title,
                    "code_location": diagnostic.code_location,
                    "source_line": diagnostic.source_line,
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
        )
    for source in (result.stdout, result.stderr, *result.error_context_texts):
        for line in (source or "").splitlines():
            stripped = line.strip()
            if stripped and any(
                marker in stripped.lower()
                for marker in ("error:", "timeouterror", "not found", "could not find", "locator resolved", "waiting for")
            ):
                parts.append(re.sub(r":\d+(?::\d+)?", ":line", stripped))
                break
    normalized = re.sub(r"\d{8,}[-\d]*", "<timestamp>", "\n".join(parts).lower())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _recovery_semantic_failure_key(result: RunnerResult, triage_category: str) -> str:
    if triage_category in {
        "detail_presentation_mismatch",
        "search_result_selection_gap",
        "post_login_intermediate_state",
        "postcondition_oracle_gap",
    }:
        return triage_category
    return _recovery_failure_fingerprint(result)


def _immutable_manifest_recovery_key(
    result: RunnerResult,
    manifest: Any,
) -> str:
    """Collapse positive-assertion/immutable-removal oscillation by value."""

    corpus = "\n".join(
        [
            result.error or "",
            result.summary or "",
            *[diagnostic.message or "" for diagnostic in result.failure_diagnostics],
        ]
    )
    if not corpus.strip() or manifest is None:
        return ""
    protected_values = [
        str(value).strip()
        for value in getattr(manifest, "protected_values", [])
        if str(value).strip()
    ]
    protected_values.extend(
        str(value).strip()
        for expectation in getattr(manifest, "required_assertions", [])
        for value in getattr(expectation, "protected_values", [])
        if str(value).strip()
    )
    immutable_rejection = "IMMUTABLE_INTENT_VALIDATION_REJECTED" in corpus
    positive_oracle_failure = bool(
        re.search(
            r"Expected page, dialog, drawer, or content panel to contain:",
            corpus,
            flags=re.I,
        )
    )
    if not (immutable_rejection or positive_oracle_failure):
        return ""
    for value in sorted(protected_values, key=len, reverse=True):
        if value in corpus:
            normalized = re.sub(r"\s+", " ", value).strip().casefold()
            return "immutable-assertion:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    return ""


def _recovery_strategy_id(owner: str, category: str, proposal_number: int) -> str:
    """Return a generic, category-aware strategy layer for the next proposal.

    The labels describe reusable repair dimensions rather than application
    pages or business names.  They are included in the recovery dossier so an
    Agent must deliberately change strategy instead of sampling the same prompt
    again after a rejected proposal.
    """

    normalized_owner = (owner or "healer").strip().lower()
    normalized_category = (category or "unknown").strip().lower()
    oracle_categories = {
        "postcondition_oracle_gap",
        "action_outcome_oracle_gap",
        "assertion_or_oracle_gap",
        "modal_oracle_or_helper_gap",
    }
    planner_layers = (
        "refresh_failed_step_evidence",
        "reobserve_active_surface_and_route",
        "reconstruct_target_transition",
        "replan_from_successful_checkpoint",
        "broaden_structural_evidence_collection",
        "reconcile_plan_with_immutable_expectation",
    )
    oracle_layers = (
        "repair_oracle_from_observed_evidence",
        "align_postcondition_with_state_transition",
        "preserve_expectation_and_change_assertion_mechanism",
        "repair_preceding_action_before_oracle",
        "regenerate_dsl_with_explicit_oracle",
        "recompile_from_immutable_plan",
    )
    interaction_layers = (
        "repair_semantic_target_and_scope",
        "repair_page_dialog_drawer_context",
        "repair_wait_and_state_transition",
        "use_alternative_observed_candidate",
        "regenerate_failed_action_from_evidence",
        "recompile_supported_helper_sequence",
    )
    generator_layers = (
        "repair_failed_dsl_action",
        "restore_business_coverage",
        "repair_helper_and_scope_contract",
        "repair_state_transition_and_wait",
        "regenerate_dsl_from_latest_evidence",
        "recompile_from_immutable_plan",
    )
    execution_context_layers = (
        "repair_wait_and_state_transition",
        "regenerate_failed_action_from_evidence",
        "recompile_supported_helper_sequence",
        "repair_semantic_target_and_scope",
        "use_alternative_observed_candidate",
    )
    if normalized_owner == "planner":
        layers = planner_layers
    elif normalized_category in oracle_categories:
        layers = oracle_layers
    elif normalized_category == "execution_context_recovery":
        layers = execution_context_layers
    elif normalized_owner == "generator":
        layers = generator_layers
    else:
        layers = interaction_layers
    index = max(0, int(proposal_number) - 1)
    cycle = index // len(layers)
    layer = layers[index % len(layers)]
    return f"{normalized_owner}:{normalized_category}:{layer}:cycle_{cycle + 1}"


def _recovery_candidate_gate_error(
    *,
    code: str,
    action_dsl: str,
    requirement: str,
    approved_plan: str,
    immutable_manifest: Any,
    enforce_semantic_contract: bool,
    enforce_static_validation: bool = True,
    enforce_manifest_validation: bool | None = None,
) -> str:
    """Reject an unsafe/unusable proposal before it consumes a Runner slot."""

    if not (code or "").strip():
        return "PROPOSAL_EMPTY_CODE: Recovery owner did not produce executable TypeScript."
    if (action_dsl or "").strip() and enforce_static_validation:
        try:
            parsed_plan = parse_action_plan_json(action_dsl)
        except ValueError as exc:
            return f"PROPOSAL_DSL_INVALID: {exc}"
        dsl_issues = validate_final_action_plan(parsed_plan)
        if dsl_issues:
            return "PROPOSAL_DSL_INVALID: " + " ".join(dsl_issues)
    if enforce_manifest_validation is None:
        enforce_manifest_validation = enforce_static_validation
    if enforce_manifest_validation:
        manifest_error = validate_immutable_manifest(
            immutable_manifest,
            requirement=requirement,
            candidate_dsl=action_dsl,
            candidate_code=code,
        )
        if manifest_error:
            return "PROPOSAL_IMMUTABLE_INTENT_REJECTED: " + manifest_error
    # Generator and Healer already run schema/static validation before returning
    # a proposal. The service repeats it for the untrusted initial candidate,
    # but recovery-owner proposals can defer the final executable check to the
    # authoritative Local Runner. Immutable intent and business coverage remain
    # mandatory here, so this relaxation cannot publish weakened expectations.
    if enforce_static_validation:
        static_error = validate_generated_code_for_runner(
            code,
            check_runtime_env=False,
            business_context=(requirement or "") + "\n" + (approved_plan or ""),
        )
        if static_error:
            return "PROPOSAL_TS_INVALID: " + static_error
    if enforce_semantic_contract:
        semantic_gaps = _single_case_action_contract_gaps(requirement, action_dsl)
        if semantic_gaps:
            return "PROPOSAL_BUSINESS_COVERAGE_GAP: " + " | ".join(semantic_gaps)
    return ""


def _generator_recovery_plan(plan_markdown: str, triage_category: str, failure_context: str) -> str:
    if triage_category == "detail_presentation_mismatch":
        override = (
            "## Recovery evidence override\n"
            "- Runner evidence proves the detail action already reached a full page or selected tab/tabpanel.\n"
            "- Do not generate expect_modal_open, modal-only CSS, or a helper that requires a dialog/drawer.\n"
            "- Use only an observed detail page title, observed detail body text, or an observed detail URL fragment as the postcondition.\n"
            "- Never use the clicked control label (for example 查看详情, 查看, 详情, View details) as detail content.\n"
            "- Verify stable business content with expect_page_or_panel_contains and add expect_url_contains only for the observed detail route.\n"
            "- If the approved flow must leave details, use return_from_detail.\n"
            "- This live Runner evidence overrides an earlier guessed presentation shape."
        )
    elif triage_category == "search_result_selection_gap":
        override = (
            "## Recovery evidence override\n"
            "- Runner evidence proves the query was entered and the named result is visible, but the result entry was not selected.\n"
            "- Replace separate/partial search handling with search_and_select using the stable search label, query value, and exact resultText.\n"
            "- Do not execute downstream assertions until search_and_select verifies a page, tab, URL, or meaningful content change.\n"
            "- Remove generic detail/order-detail assertions unless the original user instruction explicitly requested details.\n"
            "- A candidate that only changes assertions or timeouts without adding the missing result selection is not a repair."
        )
    elif triage_category == "post_login_intermediate_state":
        override = (
            "## Recovery evidence override\n"
            "- Runner evidence proves login reached a visible portal/tenant/workspace chooser even though the URL still contains /login.\n"
            "- Treat that chooser as a valid authenticated intermediate state; do not require the login URL or login DOM to disappear first.\n"
            "- Select the intended visible destination with click_text or clickTextAndMaybeSwitchPage before any URL or downstream business assertion.\n"
            "- Preserve any same-origin read-only setup Action DSL supplied by the Agent, because it contains the verified destination choice.\n"
            "- A candidate that only changes the URL assertion or timeout without adding the missing destination selection is not a repair."
        )
    elif triage_category == "execution_context_recovery":
        override = (
            "## Recovery evidence override\n"
            "- Treat Runner AGENT_ACTIVE_PAGE_CONTEXT and its activePage snapshot as authoritative; do not use the original fixture-page snapshot when a child page is active.\n"
            "- Distinguish authentication/portal restoration from an ordinary action-precondition miss. Replay the safe recovery prefix only after authentication/portal restoration or when its first step is visibly available on the current recovery root.\n"
            "- If the active URL is already a deep business route, do not restart an earlier workbench search merely because the current action target is missing. Re-observe and repair the failed current-page DSL action instead.\n"
            "- Preserve the original failed business action and immutable target. Do not choose an arbitrary textbox, lower search confidence, add first/nth, or replace the action with an assertion-only candidate."
        )
    elif triage_category == "postcondition_oracle_gap":
        override = (
            "## Recovery evidence override\n"
            "- Runner reached a concrete assertion on the active page; do not restart Planner or re-run login solely because that assertion failed.\n"
            "- Compare the failed assertion with the activePage URL/title/snapshot and the later immutable business checkpoints.\n"
            "- If the active page already proves a later requested target state, model the failed transient state and the observed downstream state as explicit alternatives (for example expect_any_text_visible), while preserving the final business assertion.\n"
            "- If no later requested checkpoint is proven, keep the failure and repair the preceding action/postcondition instead of deleting or weakening the assertion.\n"
            "- The repaired complete spec must pass Runner before it can be accepted."
        )
    else:
        override = (
            "## Generic recovery contract\n"
            "- Use the latest failure evidence below as authoritative for this proposal.\n"
            "- Preserve the immutable Requirement and successful business actions.\n"
            "- Change the failed Action DSL, helper, scope, wait, or Oracle in a way that directly addresses the classified failure.\n"
            "- Do not return the previous candidate, an assertion-only shortcut for an interaction failure, or a longer timeout without new state evidence.\n"
            "- Return a complete executable candidate; Local Runner remains the only execution authority."
        )
    return "\n\n".join(
        part
        for part in (plan_markdown.strip(), override + "\n\n" + failure_context[-16000:])
        if part
    )

def _auto_recovery_cycle_limit(request: FullAgentRunRequest) -> int:
    # Stage-local retries were superseded by the single post-Runner recovery
    # loop. Provider failover remains inside the same stage, but Planner and
    # Generator are not independently replayed before Candidate #1.
    return 1


def _closed_loop_strategy_fingerprint(result: dict[str, Any]) -> str:
    """Identify the implementation strategy separately from its failure.

    A repeated Runner failure is useful evidence, but it is not proof that the
    recovery loop is stuck when Planner, Generator, or Healer actually changed
    the executable strategy.  The outer loop uses this fingerprint to stop only
    equivalent no-progress attempts while still allowing a bounded strategy
    escalation.
    """

    triage = _closed_loop_mapping(result.get("triage"))
    history = result.get("repair_history") or []
    last_repair = (
        _closed_loop_mapping(history[-1])
        if isinstance(history, list) and history
        else {}
    )
    code = str(
        result.get("final_generated_code")
        or result.get("generated_code")
        or ""
    )
    action_dsl = str(result.get("final_action_dsl") or result.get("action_dsl") or "")
    # Once executable artifacts exist, Planner prose is supporting context rather
    # than a distinct implementation strategy.  Recovery-round annotations can
    # rewrite that prose without changing a single executable action, so hashing
    # it here would let an equivalent candidate evade the no-progress guard.
    planner_fingerprint = (
        ""
        if code.strip() or action_dsl.strip()
        else _recovery_code_fingerprint(str(result.get("plan_markdown") or ""))
    )
    payload = {
        "failedStage": str(result.get("failed_stage") or ""),
        "planner": planner_fingerprint,
        "dsl": _recovery_code_fingerprint(action_dsl),
        "behavior": recovery_behavior_fingerprint(code) if code.strip() else "",
        "owner": str(triage.get("recommended_owner") or ""),
        "action": str(triage.get("recommended_action") or ""),
        "repairStrategy": str(last_repair.get("strategy") or ""),
        "patchFingerprint": str(
            last_repair.get("patchFingerprint")
            or last_repair.get("patch_fingerprint")
            or ""
        ),
        "semanticGaps": list(result.get("semantic_contract_gaps") or []),
    }
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _closed_loop_resume_stage(result: dict[str, Any]) -> str:
    """Choose the earliest stage whose evidence is no longer trustworthy.

    A successful Planner result is a durable observation checkpoint.  Generator,
    Runner, and Healer failures do not invalidate that checkpoint unless triage
    explicitly proves that the route/page observation itself is stale or wrong.
    This keeps recovery stage-local on arbitrary sites instead of restarting a
    browser exploration for every implementation failure.
    """

    triage = _closed_loop_mapping(result.get("triage"))
    failed_stage = str(result.get("failed_stage") or "").strip().casefold()
    plan_markdown = str(
        result.get("final_plan_markdown")
        or result.get("plan_markdown")
        or ""
    ).strip()

    if not plan_markdown or "planner" in failed_stage:
        return "planner"
    if bool(triage.get("should_rerun_planner") or triage.get("shouldRerunPlanner")):
        return "planner"
    semantic_gaps = [str(value or "") for value in list(result.get("semantic_contract_gaps") or [])]
    if any("capture_order_number" in value for value in semantic_gaps):
        # A missing current-run capture source is an observation/evidence gap,
        # not merely a renderer omission. Planner must revisit the live result
        # rather than asking Generator to invent a sourceRef/evidenceRef.
        return "planner"

    owner = str(
        triage.get("recommended_owner")
        or triage.get("recommendedOwner")
        or ""
    ).strip().casefold()
    # An explicit Planner-only owner is stronger than the generic failed-stage
    # fallback. Composite owners still resume Generator when the approved plan
    # remains available; a later triage result can invalidate it explicitly.
    if owner in {"planner", "explorer", "planner_explorer"}:
        return "planner"

    if (
        bool(triage.get("should_rerun_generator") or triage.get("shouldRerunGenerator"))
        or "generator" in failed_stage
        or "runner" in failed_stage
        or bool(semantic_gaps)
        or owner
    ):
        return "generator"
    return "generator"


def _closed_loop_recovery_owner(result: dict[str, Any], *, strategy_repeated: bool) -> str:
    triage = _closed_loop_mapping(result.get("triage"))
    owner = str(triage.get("recommended_owner") or "").strip()
    if owner:
        return owner
    resume_stage = _closed_loop_resume_stage(result)
    if resume_stage == "planner":
        return "planner"
    return "generator_renderer" if strategy_repeated else "generator"


def _closed_loop_planner_checkpoint(result: dict[str, Any]) -> dict[str, Any]:
    checkpoint = _closed_loop_mapping(result.get("_planner_checkpoint"))
    if checkpoint.get("plan_markdown"):
        return checkpoint
    plan_markdown = str(
        result.get("final_plan_markdown")
        or result.get("plan_markdown")
        or ""
    ).strip()
    if not plan_markdown:
        return {}
    recovery_used = bool(result.get("planner_recovery_used"))
    return {
        "plan_markdown": plan_markdown,
        "success": bool(result.get("planner_success", True)),
        "planner_live_observed": not recovery_used,
        "planner_recovery_used": recovery_used,
        "setup_reexplore_used": False,
        "confidence": "recovered",
    }


def _public_closed_loop_result(result: dict[str, Any]) -> dict[str, Any]:
    public_result = dict(result)
    public_result.pop("_planner_checkpoint", None)
    return public_result


def _with_planner_checkpoint(
    result: dict[str, Any],
    planner: PlannerRunResult | None,
) -> dict[str, Any]:
    if planner is None or not planner.plan_markdown.strip():
        return result
    result["_planner_checkpoint"] = {
        "plan_markdown": planner.plan_markdown,
        "success": planner.success,
        "planner_live_observed": planner.planner_live_observed,
        "planner_recovery_used": planner.planner_recovery_used,
        "setup_reexplore_used": planner.setup_reexplore_used,
        "confidence": planner.confidence,
    }
    return result


def _closed_loop_recovery_feedback(
    result: dict[str, Any],
    *,
    next_round: int,
    failure_fingerprint: str,
    strategy_fingerprint: str,
    strategy_repeated: bool,
) -> str:
    """Build bounded cross-stage memory for the next existing workflow round."""

    def bounded(value: Any, limit: int) -> str:
        return compact_text(redact_sensitive_text(str(value or "")), limit, mode="tail")

    triage = _closed_loop_mapping(result.get("triage"))
    healing_input = _closed_loop_mapping(result.get("healing_input"))
    failure = _closed_loop_mapping(healing_input.get("failure"))
    active_page = _closed_loop_mapping(
        healing_input.get("activePage") or healing_input.get("active_page")
    )
    active_snapshot = bounded(
        active_page.get("accessibilitySnapshot")
        or active_page.get("accessibility_snapshot"),
        1800,
    )
    history = result.get("repair_history") or []
    attempted_strategies: list[str] = []
    if isinstance(history, list):
        for item in history:
            payload = _closed_loop_mapping(item)
            strategy = bounded(payload.get("strategy"), 160).strip()
            if strategy and strategy not in attempted_strategies:
                attempted_strategies.append(strategy)

    semantic_gaps = [
        bounded(value, 400).strip()
        for value in list(result.get("semantic_contract_gaps") or [])[:8]
        if str(value).strip()
    ]
    failure_reason = compact_text(
        redact_sensitive_text(
            str(
                failure.get("message")
                or result.get("failure_reason")
                or result.get("auto_recovery_stop_reason")
                or "The previous implementation did not pass Runner."
            )
        ),
        700,
        mode="tail",
    )
    lines = [
        f"INTERNAL_RECOVERY_ROUND={next_round}",
        f"previous_failed_stage={bounded(result.get('failed_stage') or 'unknown', 120)}",
        f"previous_terminal_status={bounded(result.get('terminal_status') or 'INTERNAL_AUTOMATION_FAILURE', 120)}",
        f"failure_type={bounded(failure.get('type'), 120)}",
        f"triage_category={bounded(triage.get('category'), 120)}",
        f"recovery_owner={_closed_loop_recovery_owner(result, strategy_repeated=strategy_repeated)}",
        f"failure_fingerprint={failure_fingerprint}",
        f"strategy_fingerprint={strategy_fingerprint}",
        f"active_page_url={bounded(active_page.get('url'), 700)}",
        f"active_page_title={bounded(active_page.get('title'), 300)}",
        f"previous_failure={failure_reason}",
    ]
    if semantic_gaps:
        lines.append("required_contract_gaps=" + " | ".join(semantic_gaps))
    if attempted_strategies:
        lines.append("attempted_repair_strategies=" + " -> ".join(attempted_strategies))
    if active_snapshot:
        lines.extend(
            [
                "previous_active_page_snapshot:",
                "```text",
                active_snapshot,
                "```",
            ]
        )
    lines.extend(
        [
            "Recovery rules:",
            "- Preserve the original business actions, targets, values, and assertions.",
            "- Treat Runner activePage URL/snapshot and structured diagnostics as newer evidence than an earlier guessed page shape.",
            "- If the active page already proves the requested route/page, do not replay earlier navigation merely because a helper precondition was guessed incorrectly; revise the failed current-page action and its postcondition.",
            "- Do not repeat an equivalent plan, Action DSL, locator, wait-only variation, assertion-only variation, or repair layer that already failed.",
            "- Choose the smallest different strategy that can create observable progress: target/page-state re-evaluation, Planner route correction, Generator DSL regeneration, helper-argument patch, then bounded local TS repair.",
            "- Runner validation remains mandatory; a changed plan or code candidate is not success by itself.",
        ]
    )
    if strategy_repeated:
        lines.append(
            "- The previous round repeated an equivalent strategy. This round must switch recovery owner or repair layer before another Runner execution."
        )
    return redact_sensitive_text("\n".join(lines))


def _closed_loop_retry_delay_seconds(round_number: int) -> float:
    raw = os.getenv("AGENT_CLOSED_LOOP_RETRY_DELAY_SECONDS", "").strip()
    try:
        configured = float(raw) if raw else 2.0
    except ValueError:
        configured = 2.0
    return max(0.0, min(30.0, configured * max(1, min(round_number, 5))))


def _closed_loop_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True, exclude_none=True)
    return {}


def _merge_harness_timeline(*sources: Any) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source in sources:
        for value in list(source or []):
            payload = _model_to_dict(value)
            if not payload:
                continue
            key = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
            if key in seen:
                continue
            seen.add(key)
            merged.append(payload)
    merged.sort(key=lambda item: str(item.get("timestamp") or ""))
    return merged


def _closed_loop_failure_fingerprint(result: dict[str, Any]) -> str:
    """Return a semantic failure identity that ignores rewritten source details."""

    runner = _closed_loop_mapping(result.get("final_runner") or result.get("runner"))
    diagnostics = runner.get("failure_diagnostics") or runner.get("failureDiagnostics") or []
    diagnostic = _closed_loop_mapping(diagnostics[0]) if isinstance(diagnostics, list) and diagnostics else {}
    healing_input = _closed_loop_mapping(result.get("healing_input"))
    failure = _closed_loop_mapping(healing_input.get("failure"))
    active_page = _closed_loop_mapping(healing_input.get("activePage") or healing_input.get("active_page"))
    parts = [
        str(result.get("terminal_status") or "INTERNAL_AUTOMATION_FAILURE"),
        str(diagnostic.get("failure_type") or diagnostic.get("failureType") or failure.get("type") or ""),
        str(diagnostic.get("failure_stage") or diagnostic.get("failureStage") or failure.get("stage") or ""),
        str(diagnostic.get("message") or failure.get("message") or result.get("failure_reason") or ""),
        str(diagnostic.get("current_url") or diagnostic.get("currentUrl") or active_page.get("url") or ""),
    ]
    semantic = redact_sensitive_text(" | ".join(parts)).casefold()
    semantic = re.sub(r"\x1b\[[0-9;]*m", "", semantic)
    semantic = re.sub(r"job_\d{8}-\d{6}-\d+_[a-z0-9_]+", "<job>", semantic)
    semantic = re.sub(r"(?:[a-z]:)?[\\/][^\r\n|]+", "<path>", semantic, flags=re.I)
    semantic = re.sub(r"\b\d+(?::\d+)+\b", "<position>", semantic)
    semantic = re.sub(r"\s+", " ", semantic).strip()
    return hashlib.sha256(semantic.encode("utf-8")).hexdigest() if semantic else ""


def _closed_loop_structured_failure_type(result: dict[str, Any]) -> str:
    runner = _closed_loop_mapping(result.get("final_runner") or result.get("runner"))
    diagnostics = runner.get("failure_diagnostics") or runner.get("failureDiagnostics") or []
    diagnostic = _closed_loop_mapping(diagnostics[0]) if isinstance(diagnostics, list) and diagnostics else {}
    healing_input = _closed_loop_mapping(result.get("healing_input"))
    failure = _closed_loop_mapping(healing_input.get("failure"))
    return str(
        diagnostic.get("failure_type")
        or diagnostic.get("failureType")
        or failure.get("type")
        or ""
    ).strip().upper()


def _closed_loop_blocking_outcome(result: dict[str, Any], stop_reason: str) -> tuple[str, str, str]:
    structured_failure_type = _closed_loop_structured_failure_type(result)
    if structured_failure_type and structured_failure_type != "BUSINESS_CONTEXT_MISSING":
        timing = "已达到单个用例的自动处理时限" if stop_reason == "elapsed_limit" else "多轮尝试仍未解决同一执行问题"
        public_failure = _public_platform_failure_message(str(result.get("failure_reason") or ""))
        return (
            "AUTOMATION_REVIEW_REQUIRED",
            f"自动执行已暂停：{timing}；系统保留了 Runner 的实际结构化失败，没有将其改写为测试数据问题。",
            public_failure,
        )

    corpus = "\n".join(
        str(value or "")
        for value in (
            result.get("failure_reason"),
            result.get("final_action_dsl"),
            _closed_loop_mapping(result.get("healing_outcome")).get("maintenanceMessage"),
        )
    )
    if "TEST_DATA_REQUIRED" in corpus or re.search(
        r"knownMessageText|expectedText|sampleValue|unresolved placeholder|测试数据|G013|"
        r"BUSINESS_CONTEXT_MISSING|existing.business.value|已存在的业务值",
        corpus,
        flags=re.I,
    ):
        return (
            "TEST_DATA_REQUIRED",
            "自动执行已暂停：用例要求输入页面中已存在的业务值，但 Planner 没有从当前列表、表格或只读详情取得可验证的非空值、来源和证据。为避免猜测，系统没有继续生成空值或伪造数据。",
            "请确认目标页面确有可用的具体记录，并核对用例中的字段名称；补齐必须由用户提供的数据后，系统可从 Planner 数据探索阶段继续。若用例本意是空值，请在对应字段步骤中明确写明“留空/清空/输入空值”。",
        )
    timing = "已达到单个用例的自动处理时限；" if stop_reason == "elapsed_limit" else "多轮尝试没有形成可靠进展；"
    return (
        "AUTOMATION_REVIEW_REQUIRED",
        f"自动执行已暂停：{timing}为避免继续偏离用例目标，系统停止了等价策略并保留全部诊断证据。"
        "系统没有保存未验证的测试代码。",
        "下一次恢复应读取本次诊断并切换恢复所有者或修复层；不得要求测试用户处理 Locator、Helper 或 Playwright 内部问题。",
    )


def _closed_loop_blocked_result(
    result: dict[str, Any],
    *,
    stop_reason: str,
    round_number: int,
    elapsed_seconds: float,
    repeated_failures: int,
    failure_fingerprint: str,
) -> dict[str, Any]:
    blocked_reason, summary, required_action = _closed_loop_blocking_outcome(result, stop_reason)
    previous_outcome = _closed_loop_mapping(result.get("healing_outcome"))
    if blocked_reason == "TEST_DATA_REQUIRED":
        outcome = HealingOutcome(
            status="HUMAN_BLOCKED",
            summary=summary,
            reason="TEST_DATA_REQUIRED",
            requiredAction=required_action,
            evidence=list(previous_outcome.get("evidence") or []),
            repairCount=int(previous_outcome.get("repairCount") or 0),
            testerVisible=True,
            internalOnly=False,
            maintenanceMessage=(
                f"closed_loop_stop_reason={stop_reason}; rounds={round_number}; "
                f"elapsed_seconds={elapsed_seconds:.1f}; repeated_failures={repeated_failures}; "
                f"failure_fingerprint={failure_fingerprint}"
            ),
        ).model_dump(mode="json", by_alias=True, exclude_none=True)
        stopped = dict(result)
        stopped.update(
            {
                "success": False,
                "final_success": False,
                "final_code_verified": False,
                "terminal_status": "HUMAN_BLOCKED",
                "failed_stage": "HUMAN_BLOCKED",
                "failure_reason": summary,
                "summary": summary,
                "healing_outcome": outcome,
                "public_outcome": _public_healing_outcome(outcome),
                "publish_test_result": False,
                "internal_recovery_pending": False,
                "closed_loop_rounds": round_number,
                "closed_loop_stop_reason": stop_reason,
                "closed_loop_blocked_reason": blocked_reason,
                "closed_loop_elapsed_seconds": round(elapsed_seconds, 3),
                "closed_loop_repeated_failures": repeated_failures,
            }
        )
        return stopped

    internal_summary = (
        "Harness exhausted the bounded implementation-recovery budget without proving a target-site defect. "
        "The failure remains an internal automation failure and was not published as a test result."
    )
    outcome = HealingOutcome(
        status="INTERNAL_AUTOMATION_FAILURE",
        summary=internal_summary,
        evidence=list(previous_outcome.get("evidence") or []),
        repairCount=int(previous_outcome.get("repairCount") or 0),
        testerVisible=False,
        internalOnly=True,
        maintenanceMessage=(
            f"closed_loop_stop_reason={stop_reason}; rounds={round_number}; "
            f"elapsed_seconds={elapsed_seconds:.1f}; repeated_failures={repeated_failures}; "
            f"failure_fingerprint={failure_fingerprint}; internal_category={blocked_reason}; "
            f"former_required_action={required_action}"
        ),
    ).model_dump(mode="json", by_alias=True, exclude_none=True)
    stopped = dict(result)
    stopped.update(
        {
            "success": False,
            "final_success": False,
            "final_code_verified": False,
            "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
            "failed_stage": "INTERNAL_AUTOMATION_FAILURE",
            "failure_reason": internal_summary,
            "summary": internal_summary,
            "healing_outcome": outcome,
            "public_outcome": _public_healing_outcome(outcome),
            "publish_test_result": False,
            "internal_recovery_pending": False,
            "internal_recovery_category": blocked_reason,
            "closed_loop_rounds": round_number,
            "closed_loop_stop_reason": stop_reason,
            "closed_loop_blocked_reason": blocked_reason,
            "closed_loop_elapsed_seconds": round(elapsed_seconds, 3),
            "closed_loop_repeated_failures": repeated_failures,
        }
    )
    return stopped


def _coverage_tokens(text: str) -> set[str]:
    normalized = normalize_instruction(text).lower()
    tokens = set(re.findall(r"[a-z0-9_]{2,}", normalized))
    for phrase in re.findall(r"[\u4e00-\u9fff]+", normalized):
        if len(phrase) <= 8:
            tokens.add(phrase)
        for index in range(max(0, len(phrase) - 1)):
            tokens.add(phrase[index : index + 2])
        for index in range(max(0, len(phrase) - 2)):
            tokens.add(phrase[index : index + 3])
    return {token for token in tokens if token.strip()}


_QUOTED_REQUIREMENT_PATTERN = re.compile(
    r'["\u201c\u300c\u300e`]([^"\u201d\u300d\u300f`\r\n]{1,80})["\u201d\u300d\u300f`]'
)


def _normalized_contract_marker(value: str) -> str:
    return re.sub(r"\s+", "", normalize_instruction(value).lower()).strip()


def _quoted_requirement_markers(text: str) -> list[str]:
    markers: list[str] = []
    seen: set[str] = set()
    for match in _QUOTED_REQUIREMENT_PATTERN.finditer(text or ""):
        marker = normalize_instruction(match.group(1)).strip(" .,:;!?()[]{}")
        normalized = _normalized_contract_marker(marker)
        if not normalized or normalized in seen or normalized in {"true", "false", "none", "null"}:
            continue
        seen.add(normalized)
        markers.append(marker)
    return markers


def _action_dsl_contract_corpus(action_dsl: str) -> list[str]:
    if not action_dsl.strip():
        return []
    try:
        plan = parse_action_plan_json(action_dsl)
    except ValueError:
        return []
    values: list[str] = []
    ignored_keys = {
        "action",
        "username",
        "password",
        "usernameEnv",
        "passwordEnv",
        "captcha",
        "captchaEnv",
        "smsCode",
        "smsCodeEnv",
        "otp",
        "otpEnv",
        "mfaCode",
        "mfaCodeEnv",
        "valueEnv",
    }

    def collect(value: object, *, key: str = "") -> None:
        if key in ignored_keys:
            return
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, list):
            for item in value:
                collect(item, key=key)
        elif isinstance(value, dict):
            for child_key, child in value.items():
                collect(child, key=str(child_key))

    for step in plan.steps:
        collect(step.model_dump(by_alias=True, exclude_none=True, exclude_unset=True))
    return [normalize_instruction(value).lower() for value in values if normalize_instruction(value)]


def _action_dsl_business_corpus(action_dsl: str) -> list[str]:
    """Return values from executable DSL steps, excluding assertions.

    The ordinary contract corpus intentionally includes expected text.  That
    is useful for quoted assertion markers, but it would let an assertion such
    as ``Refunded`` masquerade as the missing ``Refund`` click.  Business
    intent checks therefore inspect only steps that can change or navigate the
    page.
    """

    if not action_dsl.strip():
        return []
    try:
        plan = parse_action_plan_json(action_dsl)
    except ValueError:
        return []

    values: list[str] = []
    ignored_keys = {
        "action",
        "username",
        "password",
        "usernameEnv",
        "passwordEnv",
        "captcha",
        "captchaEnv",
        "smsCode",
        "smsCodeEnv",
        "otp",
        "otpEnv",
        "mfaCode",
        "mfaCodeEnv",
        "valueEnv",
    }
    expectation_actions = {
        "expect_modal_closed",
        "expect_modal_open",
        "expect_page_or_panel_contains",
        "expect_text_visible",
        "expect_text_not_visible",
        "expect_any_text_visible",
        "take_evidence_screenshot",
    }

    def collect(value: object, *, key: str = "") -> None:
        if key in ignored_keys:
            return
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, list):
            for item in value:
                collect(item, key=key)
        elif isinstance(value, dict):
            for child_key, child in value.items():
                collect(child, key=str(child_key))

    for step in plan.steps:
        action = str(getattr(step, "action", "") or "")
        if action in expectation_actions or action.startswith("expect_"):
            continue
        collect(step.model_dump(by_alias=True, exclude_none=True, exclude_unset=True))
    return [normalize_instruction(value).lower() for value in values if normalize_instruction(value)]


def _contract_marker_present(marker: str, corpus: list[str]) -> bool:
    normalized_marker = normalize_instruction(marker).lower()
    if not normalized_marker:
        return False
    if re.fullmatch(r"[a-z0-9_ -]+", normalized_marker):
        pattern = re.compile(rf"(?<![a-z0-9_]){re.escape(normalized_marker)}(?![a-z0-9_])", flags=re.I)
        return any(pattern.search(value) for value in corpus)
    compact_marker = _normalized_contract_marker(marker)
    return any(compact_marker in _normalized_contract_marker(value) for value in corpus)


def _suite_item_contract_groups(
    suite: TestSuiteDraft,
    *,
    item_kind: str,
    item_id: str,
) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    if item_kind == "route":
        route = next((candidate for candidate in suite.route_fragments if candidate.route_id == item_id), None)
        if not route:
            return groups
        for marker in _quoted_requirement_markers(route.instruction):
            groups.append({"source": "instruction", "alternatives": [marker]})
        return groups

    if item_kind == "draft":
        draft = next((candidate for candidate in suite.drafts if candidate.draft_id == item_id), None)
        if not draft:
            return groups
        for marker in _quoted_requirement_markers(draft.instruction):
            groups.append({"source": "instruction", "alternatives": [marker]})
        outcome_markers: list[str] = []
        for criterion in draft.success_criteria:
            outcome_markers.extend(_quoted_requirement_markers(criterion))
        if outcome_markers:
            groups.append({"source": "success_criteria", "alternatives": list(dict.fromkeys(outcome_markers))})
    return groups


def _suite_pipeline_contract_gaps(
    suite: TestSuiteDraft,
    runnable_items: list[dict[str, Any]],
    action_dsl: str,
) -> list[dict[str, Any]]:
    corpus = _action_dsl_contract_corpus(action_dsl)
    gaps: list[dict[str, Any]] = []
    for item in runnable_items:
        item_kind = str(item.get("kind") or "")
        item_id = str(item.get("item_id") or "")
        missing: list[dict[str, Any]] = []
        for group in _suite_item_contract_groups(suite, item_kind=item_kind, item_id=item_id):
            alternatives = [str(value) for value in group.get("alternatives") or [] if str(value).strip()]
            if alternatives and not any(_contract_marker_present(value, corpus) for value in alternatives):
                missing.append({"source": group.get("source", ""), "alternatives": alternatives})
        if missing:
            gaps.append({"item_kind": item_kind, "item_id": item_id, "missing": missing})
    return gaps


def _instruction_action_contract_gaps(instruction: str, action_dsl: str) -> list[str]:
    corpus = _action_dsl_contract_corpus(action_dsl)
    return [
        marker
        for marker in _quoted_requirement_markers(instruction)
        if not _contract_marker_present(marker, corpus)
    ]


def _platform_case_goal_text(instruction: str) -> str:
    """Return only the current case description from a platform instruction.

    Platform composes the immutable case description, precondition and source
    case text into one prompt.  A completeness gate must not require the
    current DSL to repeat labels that belong only to a prerequisite case.
    """

    priority_text = authoritative_case_definition_text(instruction)
    if priority_text != instruction:
        return normalize_instruction(priority_text)

    lines = str(instruction or "").splitlines()
    in_case_info = False
    reading_description = False
    description: list[str] = []
    for line in lines:
        heading = re.match(r"^\s*#{1,6}\s*(.+?)\s*$", line)
        if heading:
            title = normalize_instruction(heading.group(1)).casefold()
            in_case_info = title in {"用例信息", "case information", "case info"}
            if in_case_info:
                reading_description = False
                continue
            if reading_description:
                break
            continue
        if in_case_info:
            match = re.match(r"^\s*(?:描述|description)\s*[:：]\s*(.*)$", line, flags=re.I)
            if match:
                reading_description = True
                if match.group(1).strip():
                    description.append(match.group(1).strip())
                continue
        elif not reading_description:
            match = re.match(r"^\s*(?:描述|description)\s*[:：]\s*(.*)$", line, flags=re.I)
            if match:
                reading_description = True
                if match.group(1).strip():
                    description.append(match.group(1).strip())
                continue
        if reading_description and line.strip():
            description.append(line.strip())
    return normalize_instruction(" ".join(description))


def _single_case_action_contract_gaps(instruction: str, action_dsl: str) -> list[str]:
    """Find business actions omitted by a single-case Action DSL.

    The suite pipeline already has a cumulative contract gate.  Platform
    single-case runs bypass that pipeline, so they need the same protection
    before Runner is allowed to execute a partial state-changing flow.
    """

    goal = _platform_case_goal_text(instruction) or normalize_instruction(instruction)
    gaps = _instruction_action_contract_gaps(goal, action_dsl)
    normalized_goal = normalize_instruction(goal).casefold()

    # Quoted labels remain the most precise contract.  Also enforce a small,
    # deliberately conservative set of state-changing intents when the case
    # description uses natural language without quoting a button label.  This
    # closes the exact false-pass shape where an ``expect_text_visible`` step
    # says "Refunded" while no refund action exists in the executable DSL.
    business_corpus = _action_dsl_business_corpus(action_dsl)
    for intent_pattern, business_pattern in (
        (
            r"(?<!已)(?<!未)(?<!无)(?:退票|退款)",
            r"(?<!已)(?<!未)(?<!无)(?:退票|退款)|\brefund(?:ing)?\b|\breturn\b",
        ),
        (
            r"\brefund(?:ing)?\b|\breturn\s+(?:the\s+)?(?:ticket|order)\b",
            r"\brefund(?:ing)?\b|\breturn\b|退票|退款",
        ),
    ):
        match = re.search(intent_pattern, normalized_goal, flags=re.I)
        if not match:
            continue
        marker = match.group(0).strip()
        if not any(re.search(business_pattern, value, flags=re.I) for value in business_corpus):
            gaps.append(f"业务动作“{marker}”")

    # Reuse the same structural data-flow contract as Generator.  It detects
    # a current-run producer followed by a table/context consumer without
    # requiring a particular button, menu, operation, or language phrase.
    # The gate stays fail-closed when the DSL omits the runtime producer.
    try:
        plan = parse_action_plan_json(action_dsl)
    except (TypeError, ValueError):
        plan = None
    if plan is not None:
        capture = next((step for step in plan.steps if isinstance(step, CaptureOrderNumber)), None)
        runtime_dependency = requires_runtime_capture(goal, plan.steps, plan_text=action_dsl)
        # A partial Planner fallback may stop before the result table is
        # emitted.  Preserve the fail-closed contract in that case when the
        # goal still declares a current-run relationship and the DSL contains
        # a mutation candidate plus other uncovered business actions.
        partial_runtime_dependency = (
            runtime_capture_relationship_present(goal, plan.steps, plan_text=action_dsl)
            and has_runtime_producer_candidate(plan.steps)
            and bool(gaps)
        )
        if capture is None and (runtime_dependency or partial_runtime_dependency):
            gaps.append("本次业务对象捕获证据（capture_order_number）")

    deduped: list[str] = []
    seen: set[str] = set()
    for gap in gaps:
        normalized = _normalized_contract_marker(gap)
        if normalized and normalized not in seen:
            seen.add(normalized)
            deduped.append(gap)
    return deduped


def _action_dsl_report_steps(action_dsl: str) -> list[dict[str, str]]:
    """Convert business DSL actions into durable platform case-step inputs."""

    try:
        plan = parse_action_plan_json(action_dsl)
    except (TypeError, ValueError):
        return []

    steps: list[dict[str, str]] = [
        {
            "id": "agent-step-0",
            "action": "打开初始页面",
            "expectedResult": "目标页面应成功打开",
        }
    ]
    for index, step in enumerate(plan.steps, start=1):
        action = str(getattr(step, "action", "") or "").strip()
        data = step.model_dump(by_alias=True, exclude_none=True, exclude_unset=True)
        label = str(data.get("label") or "").strip()
        text = str(data.get("text") or data.get("name") or "").strip()
        value = str(data.get("value") or data.get("option") or "").strip()
        result_text = str(data.get("resultText") or "").strip()
        if action == "login_with_fields":
            business_action = "使用测试账号登录"
            expected = "登录成功并进入业务页面"
        elif action in {"click_menu_item", "click_text"}:
            business_action = f"点击“{text or label}”"
            expected = "目标菜单或业务操作应成功完成"
        elif action == "click_pagination_page":
            page_number = str(data.get("page") or "").strip()
            business_action = f"切换到第 {page_number} 页" if page_number else "切换分页"
            expected = f"第 {page_number} 页应成为当前页" if page_number else "目标页应成为当前页"
        elif action == "expand_sidebar_group":
            business_action = f"展开侧边栏“{text or label}”"
            expected = "侧边栏子菜单应显示"
        elif action == "click_sidebar_item":
            business_action = f"点击侧边栏“{text or label}”"
            expected = "目标业务页面应打开"
        elif action == "fill_field":
            field_name = label or "目标字段"
            business_action = f"在“{field_name}”中输入测试数据"
            expected = f"字段“{field_name}”应成功填入数据"
        elif action in {"search", "search_and_select"}:
            target = value or result_text
            business_action = f"搜索并选择“{target}”" if target else "执行页面搜索"
            expected = f"搜索结果应包含“{target}”" if target else "搜索结果应正常显示"
        elif action == "select_option":
            business_action = f"在“{label}”中选择“{value}”"
            expected = "选项应成功选中"
        elif action == "capture_order_number":
            key = str(data.get("contextKey") or "createdOrderNumber").strip()
            business_action = f"捕获本次订单号并保存为“{key}”"
            expected = "订单号应来自本次业务动作的可靠证据"
        elif action == "click_table_row_action":
            operation = str(data.get("actionText") or "目标操作").strip()
            business_action = f"在目标表格行点击“{operation}”"
            expected = "目标行操作应成功完成"
        elif action in {"expect_text_visible", "expect_any_text_visible", "expect_page_or_panel_contains"}:
            texts = data.get("texts") or ([data.get("text")] if data.get("text") else [])
            visible = [str(item).strip() for item in texts if str(item).strip()]
            joined = "、".join(visible[:5])
            business_action = f"验证页面或弹窗包含“{joined}”" if joined else "验证页面或弹窗符合预期"
            expected = f"页面应显示“{joined}”" if joined else "页面状态应符合用例预期"
        elif action == "expect_text_not_visible":
            hidden = [str(item).strip() for item in data.get("texts", []) if str(item).strip()]
            joined = "、".join(hidden[:5])
            business_action = f"验证页面未出现“{joined}”" if joined else "验证页面未出现禁止内容"
            expected = f"页面不应显示“{joined}”" if joined else "禁止内容不应出现在活动页面"
        elif action in {"expect_modal_open", "close_modal", "expect_modal_closed", "return_from_detail"}:
            business_action = {
                "expect_modal_open": "验证目标弹窗已打开",
                "close_modal": "关闭当前弹窗",
                "expect_modal_closed": "验证目标弹窗已关闭",
                "return_from_detail": "返回列表或上一层页面",
            }[action]
            expected = "弹窗或页面状态应符合预期"
        elif action == "take_evidence_screenshot":
            business_action = f"采集证据截图“{str(data.get('name') or 'evidence')}”"
            expected = "证据截图应成功保存"
        else:
            business_action = action or "执行 DSL 业务步骤"
            expected = "步骤应成功完成"
        steps.append(
            {
                "id": f"agent-step-{index}",
                "action": business_action,
                "expectedResult": expected,
            }
        )
    return steps


def _platform_structured_steps_need_refresh(existing_steps: object) -> bool:
    """Whether platform steps are only the generic one-page placeholder.

    A case can already contain a seed step such as ``打开页面 {{baseUrl}}``.
    Treating any non-empty list as authoritative leaves native reports stuck
    on that one line forever, while replacing authored business steps would be
    destructive.  Refresh only an empty list or a list made entirely of these
    generic seed steps.
    """

    if not isinstance(existing_steps, list):
        return True
    normalized_steps = [step for step in existing_steps if isinstance(step, dict)]
    if not normalized_steps:
        return True

    def is_generic(step: dict[str, object]) -> bool:
        action = normalize_instruction(str(step.get("action") or "")).casefold()
        compact_action = re.sub(r"\s+", "", action)
        generic_action = (
            "打开页面" in compact_action
            or "打开初始页面" in compact_action
            or "open page" in action
            or "open initial page" in action
            or "{{baseurl}}" in action
            or compact_action in {"打开", "open"}
        )
        # The action itself is the placeholder signal.  Seed cases differ in
        # whether they supply a generic expected-result sentence, so checking
        # that sentence would miss the exact one-step report defect.
        return generic_action

    return all(is_generic(step) for step in normalized_steps)


def _suite_pipeline_recovery_instruction(
    *,
    request_instruction: str,
    suite: TestSuiteDraft,
    runnable_items: list[dict[str, Any]],
    gaps: list[dict[str, Any]],
) -> str:
    ordered_contract: list[str] = []
    for index, item in enumerate(runnable_items, start=1):
        item_kind = str(item.get("kind") or "")
        item_id = str(item.get("item_id") or "")
        instruction = str(item.get("instruction") or "")
        ordered_contract.append(f"{index}. [{item_kind}:{item_id}] {instruction}")
    missing_lines: list[str] = []
    for gap in gaps:
        markers = [
            " / ".join(str(value) for value in group.get("alternatives") or [])
            for group in gap.get("missing") or []
        ]
        missing_lines.append(f"- {gap.get('item_kind')}:{gap.get('item_id')}: {', '.join(markers)}")
    return "\n\n".join(
        [
            "Auto detected that the cumulative suite Action DSL omitted required business stages. Re-explore from the initial URL and produce one complete executable plan for the entire suite.",
            "Execute every ordered item below in sequence. Do not replace state-producing actions with pre-existing records or a pre-existing success state. For example, a later order/refund assertion must use the record created earlier in this same run.",
            "Full user requirement:",
            request_instruction.strip() or suite.source_requirement.strip(),
            "Ordered suite execution contract:",
            "\n".join(ordered_contract),
            "Missing coverage detected in the previous candidate:",
            "\n".join(missing_lines),
            "The Generator-Compatible Action Outline must contain all missing UI actions and terminal assertions before Runner is allowed to start.",
        ]
    )


def _instruction_requires_suite_contract(instruction: str) -> bool:
    text = normalize_instruction(instruction)
    if len(text) < 160:
        return False
    sequence_count = len(
        re.findall(
            r"(?:->|\u2192|\bthen\b|\bafter\b|\bnext\b|\u7136\u540e|\u968f\u540e|\u63a5\u7740|\u4e4b\u540e|\u518d)",
            text,
            flags=re.I,
        )
    )
    state_change = bool(
        re.search(
            r"buy|purchase|issue\s+ticket|refund|submit|create|delete|cancel|\u8d2d\u7968|\u4e70\u7968|\u51fa\u7968|\u9000\u7968|\u9000\u6b3e|\u63d0\u4ea4|\u521b\u5efa|\u5220\u9664",
            text,
            flags=re.I,
        )
    )
    return sequence_count >= 2 and state_change


def _asset_chain_search_text(assets: list[RouteNodeAsset]) -> str:
    values: list[str] = []
    for asset in assets:
        values.extend(
            [
                asset.asset_id,
                asset.title,
                asset.instruction,
                asset.start,
                asset.end,
                asset.checkpoint.url_hint,
                asset.checkpoint.notes,
                " ".join(asset.checkpoint.visible_texts),
                " ".join(asset.tags),
                asset.plan_markdown,
                asset.action_dsl,
            ]
        )
    return normalize_instruction(" ".join(value for value in values if value))


def _asset_instruction_coverage_score(assets: list[RouteNodeAsset], instruction: str) -> float:
    query = normalize_instruction(instruction)
    if not assets or not query:
        return 0.0
    haystack = _asset_chain_search_text(assets)
    if not haystack:
        return 0.0
    query_lower = query.lower()
    haystack_lower = haystack.lower()
    query_tokens = _coverage_tokens(query)
    asset_tokens = _coverage_tokens(haystack)
    overlap = len(query_tokens & asset_tokens)
    denominator = max(1, min(len(query_tokens), len(asset_tokens)))
    score = overlap / denominator
    if query_lower in haystack_lower:
        score += 0.2
    last_asset = assets[-1]
    endpoint_text = normalize_instruction(
        " ".join(
            [
                last_asset.title,
                last_asset.end,
                last_asset.checkpoint.url_hint,
                " ".join(last_asset.checkpoint.visible_texts),
            ]
        )
    ).lower()
    if endpoint_text:
        endpoint_tokens = _coverage_tokens(endpoint_text)
        endpoint_overlap = len(query_tokens & endpoint_tokens)
        endpoint_denominator = max(1, min(len(query_tokens), len(endpoint_tokens)))
        if endpoint_overlap / endpoint_denominator >= 0.55:
            score += 0.18
    return round(min(score, 1.0), 4)


def _asset_endpoint_coverage_score(assets: list[RouteNodeAsset], target: str) -> float:
    query = normalize_instruction(target)
    if not assets or not query:
        return 0.0
    last_asset = assets[-1]
    endpoint_text = normalize_instruction(
        " ".join(
            [
                last_asset.title,
                last_asset.instruction,
                last_asset.end,
                last_asset.checkpoint.url_hint,
                last_asset.checkpoint.notes,
                " ".join(last_asset.checkpoint.visible_texts),
            ]
        )
    )
    if not endpoint_text:
        return 0.0
    query_tokens = _coverage_tokens(query)
    endpoint_tokens = _coverage_tokens(endpoint_text)
    overlap = len(query_tokens & endpoint_tokens)
    denominator = max(1, min(len(query_tokens), len(endpoint_tokens)))
    score = overlap / denominator
    if query.lower() in endpoint_text.lower():
        score += 0.2
    return round(min(score, 1.0), 4)


def _suite_route_reuse_target_text(suite: TestSuiteDraft | None, item_id: str) -> str:
    if not suite or not item_id:
        return ""
    route = next((candidate for candidate in suite.route_fragments if candidate.route_id == item_id), None)
    if not route:
        return ""
    return normalize_instruction(
        " ".join(
            [
                route.title,
                route.end,
                route.checkpoint.url_hint,
                route.checkpoint.notes,
                " ".join(route.checkpoint.visible_texts),
            ]
        )
    )


def _route_context_text(route: RouteFragment | None) -> str:
    if not route:
        return ""
    return normalize_instruction(
        "\n".join(
            [
                route.title,
                route.instruction,
                route.start,
                route.end,
                route.checkpoint.url_hint,
                route.checkpoint.notes,
                "\n".join(route.checkpoint.visible_texts),
                "\n".join(route.route_asset_match_notes),
            ]
        )
    )


def _draft_context_text(draft: TestCaseDraft | None) -> str:
    if not draft:
        return ""
    return normalize_instruction(
        "\n".join(
            [
                draft.title,
                draft.instruction,
                draft.starts_from,
                "\n".join(draft.preconditions),
                "\n".join(draft.success_criteria),
                "\n".join(draft.data_requirements),
                "\n".join(draft.tags),
                "\n".join(draft.route_asset_match_notes),
                draft.notes,
            ]
        )
    )


def _suite_item_auth_context_text(
    suite: TestSuiteDraft | None,
    *,
    item_kind: str = "",
    item_id: str = "",
    fallback_instruction: str = "",
    global_instruction: str = "",
) -> str:
    parts = [_runtime_auth_context_text(), global_instruction, suite.source_requirement if suite else "", fallback_instruction]
    if suite and item_id:
        if item_kind != "draft":
            route = next((candidate for candidate in suite.route_fragments if candidate.route_id == item_id), None)
            if route:
                parts.append(_route_context_text(route))
        if item_kind != "route":
            draft = next((candidate for candidate in suite.drafts if candidate.draft_id == item_id), None)
            if draft:
                parts.append(_draft_context_text(draft))
                if draft.depends_on_route:
                    parts.extend(
                        _route_context_text(route)
                        for route in suite.route_fragments
                        if route.route_id == draft.depends_on_route
                        or route.title == draft.depends_on_route
                        or route.end == draft.depends_on_route
                    )
    return "\n".join(part for part in parts if part).strip()

def _explicit_target_url_from_instruction(instruction: str) -> str:
    text = authoritative_case_definition_text(instruction) or ""
    trailing_punctuation = ".,;:!?)]}>\u3002\uff0c\uff1b\uff1a\uff01\uff1f\uff09\u3011\u300b"
    target_intent = re.compile(
        r"target\s*(?:url|address)|\b(?:visit|open|navigate(?:\s+to)?|go\s+to|access|load)\b|"
        r"\u76ee\u6807(?:url|\u5730\u5740|\u7f51\u5740)|\u8bbf\u95ee|\u6253\u5f00|\u8fdb\u5165|\u5bfc\u822a\u5230",
        flags=re.I,
    )
    for match in re.finditer(r"https?://[^\s<>\"'\u3002\uff0c\uff1b\uff1a\uff01\uff1f\uff09\u3011\u300b]+", text, flags=re.I):
        nearby_context = text[max(0, match.start() - 48) : match.end() + 24]
        if target_intent.search(nearby_context):
            return match.group(0).rstrip(trailing_punctuation)
    bare_target = re.compile(
        r"(?<![@\w./-])"
        r"(?P<host>(?:www\.)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
        r"(?P<port>:\d{2,5})?"
        r"(?P<path>/[^\s<>\"'\u3002\uff0c\uff1b\uff1a\uff01\uff1f\uff09\u3011\u300b]*)?",
        flags=re.I,
    )
    artifact_suffixes = {
        "png",
        "jpg",
        "jpeg",
        "gif",
        "webp",
        "svg",
        "pdf",
        "txt",
        "md",
        "json",
        "xml",
        "yaml",
        "yml",
        "csv",
        "tsv",
        "zip",
        "trace",
        "webm",
        "mp4",
        "doc",
        "docx",
        "xls",
        "xlsx",
        "ppt",
        "pptx",
        "js",
        "ts",
    }
    for match in bare_target.finditer(text):
        nearby_context = text[max(0, match.start() - 48) : match.end() + 24]
        if not target_intent.search(nearby_context):
            continue
        candidate = match.group(0).rstrip(trailing_punctuation)
        # Evidence names and attachments often follow verbs such as "open" or
        # "capture" (for example `case-detail-open.png`).  They satisfy the
        # syntax of a scheme-less hostname but are not navigation targets.
        # Reject only an unqualified single-label file-shaped host; real URLs
        # with an explicit scheme, port, path, `www`, or multi-label hostname
        # remain eligible.
        host = str(match.group("host") or "")
        suffix = host.rsplit(".", 1)[-1].casefold() if "." in host else ""
        looks_like_file_reference = bool(
            suffix in artifact_suffixes
            and not str(match.group("port") or "")
            and not str(match.group("path") or "")
            and not host.casefold().startswith("www.")
            and host.count(".") == 1
        )
        if looks_like_file_reference:
            continue
        return f"https://{candidate}"
    return ""


_API_ENDPOINT_INTENT_PATTERN = re.compile(
    r"\b(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+/|\bAPI\b|OpenAPI|Swagger|"
    r"接口|状态码|响应体|鉴权",
    flags=re.I,
)
_UI_WORKFLOW_INTENT_PATTERN = re.compile(
    r"登录|进入|门户|页面|点击|输入|弹窗|导航|浏览器|login|navigate|click|page|browser",
    flags=re.I,
)


def _looks_like_ui_only_instruction(instruction: str) -> bool:
    text = authoritative_case_definition_text(instruction) or ""
    return bool(_UI_WORKFLOW_INTENT_PATTERN.search(text)) and not bool(
        _API_ENDPOINT_INTENT_PATTERN.search(text)
    )


def _instruction_explicitly_requires_authentication(instruction: str) -> bool:
    text = str(authoritative_case_definition_text(instruction) or "")
    return bool(
        re.search(
            r"(?:登录|登陆|认证|账号密码|用户名密码|验证码登录)|"
            r"\b(?:log\s*in|login|sign\s*in|authenticate|authentication)\b",
            text,
            flags=re.I,
        )
    )


def _runtime_auth_context_text(*, authentication_required: bool = False) -> str:
    strategy = os.getenv("TEST_AUTH_STRATEGY", "").strip().lower()
    if strategy not in {"password_login", "username_password", "phone_sms", "manual_token"}:
        return ""
    if strategy == "username_password":
        strategy = "password_login"
    has_username = bool(os.getenv("TEST_USERNAME", "").strip())
    has_password = bool(os.getenv("TEST_PASSWORD", "").strip())
    has_captcha = bool(os.getenv("TEST_CAPTCHA", "").strip())
    has_phone = bool(os.getenv("TEST_PHONE", "").strip())
    has_sms = bool(os.getenv("TEST_SMS_CODE", "").strip())
    lines = [
        "Platform runtime authentication contract:",
        f"platform_auth_strategy={strategy}",
        f"platform_auth_required={'required' if authentication_required else 'conditional'}",
    ]
    if authentication_required:
        lines.extend(
            [
                "The current case explicitly requires authentication or a post-login route; the executable Action DSL must include the configured login strategy unless verified setup already provides it.",
                "Do not downgrade the login requirement to a public-page observation or remove it during Generator normalization.",
            ]
        )
    else:
        lines.extend(
            [
                "Credentials are available only if the current case or the observed page actually requires authentication.",
                "Do not add a login step merely because credentials are configured. Observe the target first; public pages must remain public-page flows.",
            ]
        )
    if strategy == "password_login":
        lines.extend(
            [
                "If authentication is required, use account/password login with TEST_USERNAME and TEST_PASSWORD.",
                "TEST_USERNAME and TEST_PASSWORD are environment-variable identifiers, never literal field values. Planner browser exploration must not type these names; Generator must use usernameEnv/passwordEnv and deterministic Runner resolves the secrets.",
                "Likewise, TEST_CAPTCHA is an identifier: use captchaEnv when needed and never type the text TEST_CAPTCHA into a page.",
                "When login is required, do not choose phone/SMS login, mobile-login tabs, TEST_PHONE, or TEST_SMS_CODE for this run.",
                f"TEST_USERNAME configured: {str(has_username).lower()}",
                f"TEST_PASSWORD configured: {str(has_password).lower()}",
            ]
        )
        if has_captcha:
            lines.append("If the observed login form requires it, TEST_CAPTCHA is available as captcha, not smsCode.")
    elif strategy == "phone_sms":
        lines.extend(
            [
                "If authentication is required, use phone/SMS login with TEST_PHONE and TEST_SMS_CODE.",
                "When login is required, do not replace phone/SMS login with TEST_USERNAME or TEST_PASSWORD.",
                f"TEST_PHONE configured: {str(has_phone).lower()}",
                f"TEST_SMS_CODE configured: {str(has_sms).lower()}",
            ]
        )
    elif strategy == "manual_token":
        lines.append("A managed token is available if the observed route requires it. Do not invent login steps from stale route assets.")
    lines.append("End platform runtime authentication contract.")
    return "\n".join(lines)


def _instruction_with_runtime_auth_context(instruction: str) -> str:
    context = _runtime_auth_context_text(
        authentication_required=_instruction_explicitly_requires_authentication(instruction)
    )
    if not context:
        return instruction
    if "platform_auth_strategy=" in instruction.lower():
        return instruction
    return "\n\n".join(
        [
            context,
            "Current route/case instruction:",
            instruction.strip(),
        ]
    ).strip()


def _manifest_requirement_candidate(manifest: Any, *candidates: str) -> str:
    """Recover the original business requirement from runtime-only wrappers.

    Planner/Generator receive a runtime authentication contract prepended to the
    original instruction.  That contract is execution context, not business
    intent, and must never replace the requirement whose hash was frozen in the
    Manifest.  Return only a candidate whose normalized hash matches the frozen
    value; an unrelated instruction is deliberately rejected by the caller.
    """

    expected_hash = str(getattr(manifest, "original_requirement_hash", "") or "")
    if not expected_hash:
        return ""

    def matches(value: str) -> str:
        cleaned = str(value or "").strip()
        normalized = re.sub(r"\s+", " ", cleaned).strip()
        if not normalized:
            return ""
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        return cleaned if digest == expected_hash else ""

    for value in candidates:
        direct = matches(value)
        if direct:
            return direct
        wrapped = re.search(
            r"(?is)\bCurrent route/case instruction:\s*(?P<requirement>.+)$",
            str(value or ""),
        )
        if wrapped:
            recovered = matches(wrapped.group("requirement"))
            if recovered:
                return recovered
    return ""


def _filter_setup_action_dsl_for_auth_context(
    setup_action_dsl: str,
    auth_context: str,
    *extra_context: str,
) -> tuple[str, str]:
    contract_text = "\n\n".join(part.strip() for part in (auth_context, *extra_context) if part and part.strip())
    filtered, note = _compatible_setup_action_dsl(setup_action_dsl, contract_text)
    return filtered, note or ""


def _action_dsl_step_count(action_dsl: str) -> int:
    if not action_dsl.strip():
        return 0
    try:
        return len(parse_action_plan_json(action_dsl).steps)
    except ValueError:
        return 0


def _action_dsl_requires_login(action_dsl: str) -> bool:
    if not action_dsl.strip():
        return False
    try:
        action_plan = parse_action_plan_json(action_dsl)
    except ValueError:
        return False
    login_click_pattern = re.compile(
        r"login|sign\s*in|log\s*in|登录|登陆|手机号登录|手机登录|短信登录|验证码登录|发送验证码|重新发送",
        flags=re.I,
    )
    login_field_pattern = re.compile(
        r"password|passwd|pwd|captcha|sms|otp|mfa|密码|验证码|短信|手机号|手机号码|账号|帐号|用户名",
        flags=re.I,
    )
    for step in action_plan.steps:
        action = str(getattr(step, "action", "") or "")
        if action == "login_with_fields":
            return True
        text = str(getattr(step, "text", "") or "")
        label = str(getattr(step, "label", "") or "")
        if action in {"click_text", "click_menu_item", "expand_sidebar_group", "click_sidebar_item"} and login_click_pattern.search(text):
            return True
        if action == "fill_field" and login_field_pattern.search(label):
            return True
    return False


def _runtime_login_recovery_setup_action_dsl(action_dsl: str) -> str:
    """Retain only the deterministic login prefix after a reusable route fails.

    Dropping the complete setup leaves Planner Explorer on a login page without
    access to secret values.  Retrying the prefix through ``login_with_fields``
    lets a fresh MCP session use the same run-scoped credentials while removing
    the stale post-login navigation that caused setup validation to fail.
    """

    if not action_dsl.strip():
        return ""
    try:
        plan = parse_action_plan_json(action_dsl)
    except ValueError:
        return ""
    login_indexes = [
        index
        for index, step in enumerate(plan.steps)
        if isinstance(step, LoginWithFields)
    ]
    if not login_indexes:
        return ""
    last_login_index = login_indexes[-1]
    return action_plan_to_json(
        ActionPlan(
            steps=list(plan.steps[: last_login_index + 1]),
            notes=[
                *plan.notes,
                "Planner setup recovery retained only the run-scoped login prefix and removed stale post-login navigation.",
            ],
        )
    )


def _auth_neutral_route_tail(action_dsl: str) -> str:
    """Remove a stored authentication prefix while preserving its navigation tail.

    This is used only after live Planner evidence confirms the current platform
    route needs a different runtime auth strategy. It lets a password-login run
    reuse a same-origin "choose portal -> open module" tail recorded by an older
    phone/SMS route without replaying that route's credentials or login mode.
    """

    if not action_dsl.strip():
        return ""
    try:
        plan = parse_action_plan_json(action_dsl)
    except ValueError:
        return ""

    login_click = re.compile(
        r"^(?:login|log\s*in|sign\s*in|登录|登陆|用户名登录|账号登录|密码登录|手机号登录|手机登录|"
        r"短信登录|验证码登录|发送验证码|获取验证码|重新发送)$",
        flags=re.I,
    )
    auth_field = re.compile(
        r"username|account|password|passwd|pwd|phone|mobile|sms|captcha|otp|mfa|"
        r"用户名|账号|帐户|密码|手机号|短信|验证码|校验码|动态码",
        flags=re.I,
    )
    last_auth_index = -1
    for index, step in enumerate(plan.steps):
        if isinstance(step, LoginWithFields):
            last_auth_index = index
            continue
        if isinstance(step, FillField) and auth_field.search(step.label):
            last_auth_index = index
            continue
        if isinstance(step, ClickText) and login_click.fullmatch(step.text.strip()):
            last_auth_index = index

    if last_auth_index < 0:
        return action_dsl
    tail_steps = list(plan.steps[last_auth_index + 1 :])
    has_navigation = any(
        isinstance(step, (ClickText, ClickMenuItem, ClickSidebarItem))
        for step in tail_steps
    )
    if not tail_steps or not has_navigation:
        return ""
    return action_plan_to_json(
        ActionPlan(
            steps=tail_steps,
            notes=[
                *plan.notes,
                "Agent removed an incompatible stored authentication prefix and retained only the same-origin navigation tail.",
            ],
        )
    )


def _text_mentions_login_or_security(text: str) -> bool:
    return bool(
        re.search(
            r"login|sign\s*in|log\s*in|sms|captcha|otp|mfa|\u767b\u5f55|\u767b\u9646|\u9a8c\u8bc1\u7801|\u77ed\u4fe1|\u624b\u673a\u53f7|\u5bc6\u7801",
            text or "",
            flags=re.I,
        )
    )


def _skip_auto_generator_live_verify(
    setup_action_dsl: str,
    approved_plan: str,
    goal_text: str,
    *,
    verified_login_path: bool,
) -> bool:
    """Skip only an unverified executable login path, not a configured account.

    Platform auth context may mention password_login even for a public website.
    It must not suppress Generator live verification unless the actual setup or
    Planner action outline contains login_with_fields.
    """

    login_required = bool(
        _action_dsl_requires_login(setup_action_dsl)
        or "login_with_fields" in approved_plan.lower()
        or _text_mentions_login_or_security(goal_text)
    )
    return bool(login_required and not verified_login_path)


def _setup_reexplore_instruction(
    *,
    instruction: str,
    auth_context: str,
    setup_action_dsl: str,
) -> str:
    if not _action_dsl_requires_login(setup_action_dsl):
        return ""
    context = auth_context.strip() or instruction.strip()
    if not context:
        return ""
    return "\n\n".join(
        [
            "Auto setup replay for the reusable login route failed. Re-explore from the initial URL and build a fresh executable route instead of reusing the stale setup.",
            "The recovered Planner plan and Generator-Compatible Action Outline must cover the complete executable path from the initial URL, including login/security-code entry, portal/module navigation, and the current terminal route. Do not return only the route tail.",
            "Use `login_with_fields` for account/password login when TEST_USERNAME/TEST_PASSWORD are required, and include TEST_CAPTCHA/explicit captcha only when the login form requires it. For phone/SMS login, preserve the explicit phone and SMS/verification-code values from the goal or runtime context and do not replace them with TEST_USERNAME/TEST_PASSWORD.",
            "Do not stop at the login page, portal selector, home page, search field, search result, or any other intermediate page while the current route still has later navigation to complete.",
            "Full Auto goal and authentication context:",
            context,
            "Current route/case that must be completed:",
            instruction.strip(),
        ]
    )


def _action_step_key(step: object) -> str:
    if hasattr(step, "model_dump_json"):
        return step.model_dump_json(by_alias=True, exclude_none=True, exclude_unset=True)
    return json.dumps(step, ensure_ascii=False, sort_keys=True)


def _action_step_keys(steps: list[object]) -> list[str]:
    return [_action_step_key(step) for step in steps]


def _steps_start_with(steps: list[object], prefix: list[object]) -> bool:
    if len(prefix) > len(steps):
        return False
    return _action_step_keys(steps[: len(prefix)]) == _action_step_keys(prefix)


def _steps_contain_sequence(steps: list[object], candidate: list[object]) -> bool:
    if not candidate:
        return True
    if len(candidate) > len(steps):
        return False
    step_keys = _action_step_keys(steps)
    candidate_keys = _action_step_keys(candidate)
    window_size = len(candidate_keys)
    return any(step_keys[index : index + window_size] == candidate_keys for index in range(len(step_keys) - window_size + 1))


def _shared_leading_step_count(left: list[object], right: list[object]) -> int:
    count = 0
    for left_step, right_step in zip(left, right):
        if _action_step_key(left_step) != _action_step_key(right_step):
            break
        count += 1
    return count


def _suffix_prefix_overlap_count(left: list[object], right: list[object]) -> int:
    max_overlap = min(len(left), len(right))
    left_keys = _action_step_keys(left)
    right_keys = _action_step_keys(right)
    for size in range(max_overlap, 0, -1):
        if left_keys[-size:] == right_keys[:size]:
            return size
    return 0


def _is_checkpoint_only_plan(steps: list[object]) -> bool:
    if not steps:
        return False
    checkpoint_actions = {
        "expect_text_visible",
        "expect_text_not_visible",
        "expect_any_text_visible",
        "expect_page_or_panel_contains",
        "expect_url_contains",
        "expect_modal_open",
        "expect_modal_closed",
        "take_evidence_screenshot",
    }
    return all(str(getattr(step, "action", "") or "") in checkpoint_actions for step in steps)


def _merge_action_steps(
    combined_steps: list[object],
    next_steps: list[object],
    *,
    divergent_prefix_policy: str,
) -> list[object]:
    if not combined_steps:
        return list(next_steps)
    if not next_steps:
        return list(combined_steps)
    if _steps_start_with(next_steps, combined_steps):
        return list(next_steps)
    if _steps_start_with(combined_steps, next_steps) or _steps_contain_sequence(combined_steps, next_steps):
        return list(combined_steps)

    overlap = _suffix_prefix_overlap_count(combined_steps, next_steps)
    if overlap:
        return [*combined_steps, *next_steps[overlap:]]

    shared_prefix_count = _shared_leading_step_count(combined_steps, next_steps)
    if shared_prefix_count:
        if divergent_prefix_policy == "skip":
            return list(combined_steps)
        return [*combined_steps, *next_steps[shared_prefix_count:]]

    if divergent_prefix_policy == "skip" and _is_checkpoint_only_plan(next_steps):
        return list(combined_steps)
    return [*combined_steps, *next_steps]


def _strip_action_dsl_prefix(action_dsl: str, prefix_dsl: str) -> str:
    if not action_dsl.strip() or not prefix_dsl.strip():
        return action_dsl
    try:
        plan = parse_action_plan_json(action_dsl)
        prefix_plan = parse_action_plan_json(prefix_dsl)
    except ValueError:
        return action_dsl
    if not prefix_plan.steps or not _steps_start_with(plan.steps, prefix_plan.steps):
        return action_dsl
    tail_steps = list(plan.steps[len(prefix_plan.steps) :])
    if not tail_steps:
        return ""
    notes = [
        *plan.notes,
        f"Stripped {len(prefix_plan.steps)} verified setup step(s) before saving the pipeline segment.",
    ]
    return action_plan_to_json(ActionPlan(steps=tail_steps, notes=notes))


def _compose_action_dsl_sequence(parts: list[tuple[str, str]], *, divergent_prefix_policy: str = "append_tail") -> str:
    combined_steps: list[object] = []
    combined_notes: list[str] = []
    labels: list[str] = []
    for label, raw_dsl in parts:
        if not raw_dsl.strip():
            continue
        plan = parse_action_plan_json(raw_dsl)
        if not plan.steps:
            continue
        combined_steps = _merge_action_steps(
            combined_steps,
            list(plan.steps),
            divergent_prefix_policy=divergent_prefix_policy,
        )
        if label:
            labels.append(label)
            combined_notes.append(f"Pipeline segment: {label}.")
        combined_notes.extend(plan.notes)
    if not combined_steps:
        return ""
    if labels:
        combined_notes.append(f"Composed pipeline Action DSL: {' -> '.join(labels)}.")
    return action_plan_to_json(ActionPlan(steps=combined_steps, notes=combined_notes))


def _render_action_dsl_code(*, action_dsl: str, instruction: str, initial_url: str | None) -> str:
    if not action_dsl.strip():
        return ""
    plan = normalize_runtime_action_plan(parse_action_plan_json(action_dsl))
    code = render_playwright_test(
        TestTask(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider="",
            llm_model="",
        ),
        plan,
    )
    validation_error = validate_generated_code_for_runner(code, check_runtime_env=False)
    if validation_error:
        raise ValueError(f"Rendered Playwright code failed Runner preflight: {validation_error}")
    return code


def _asset_chain_incremental_dsls(asset_ids: list[str]) -> list[tuple[RouteNodeAsset, str]]:
    segments: list[tuple[RouteNodeAsset, str]] = []
    previous_dsl = ""
    for asset in expand_route_asset_chain(asset_ids):
        prefix_dsl = compose_asset_action_dsl([asset.asset_id])
        if not prefix_dsl.strip():
            segments.append((asset, ""))
            previous_dsl = prefix_dsl
            continue
        segment_dsl = _strip_action_dsl_prefix(prefix_dsl, previous_dsl)
        segments.append((asset, segment_dsl or prefix_dsl))
        previous_dsl = prefix_dsl
    return segments


def _append_context_section(parts: list[str], title: str, body: str) -> None:
    cleaned = body.strip()
    if cleaned:
        parts.extend([f"## {title}", cleaned])


def _route_asset_chain_details(asset_ids: list[str]) -> list[dict[str, Any]]:
    return [
        {
            "asset_id": asset.asset_id,
            "title": asset.title,
            "start": asset.start,
            "end": asset.end,
            "checkpoint": asset.checkpoint.model_dump(),
            "depends_on_assets": list(asset.depends_on_assets),
            "has_plan": bool(asset.plan_markdown.strip()),
            "has_action_dsl": bool(asset.action_dsl.strip()),
            "has_generated_code": bool(asset.generated_code.strip()),
            "runner_run_dir": asset.runner_run_dir,
        }
        for asset in expand_route_asset_chain(asset_ids)
    ]


_CONTEXT_BUDGET_STEP_RE = re.compile(
    r"^(?P<label>.+?) context budget (?P<status>compacted|within budget): "
    r"~(?P<estimated>\d+) tokens \(target (?P<target>\d+), hard (?P<hard>\d+)\)\."
)
_GRAPH_HISTORY_COMPACTION_RE = re.compile(
    r"^Planner conversation history compacted before model call: "
    r"~(?P<original>\d+) -> ~(?P<estimated>\d+) tokens; "
    r"omitted (?P<omitted>\d+) earlier messages, kept (?P<kept>\d+) recent messages\."
)


def _context_budget_status(events: list[dict[str, Any]]) -> dict[str, Any]:
    compacted_count = sum(1 for item in events if bool(item.get("compressed")))
    stages: dict[str, dict[str, Any]] = {}
    for item in events:
        stage = str(item.get("stage") or "")
        if not stage:
            continue
        previous = stages.get(stage, {})
        stages[stage] = {
            "event_count": int(previous.get("event_count") or 0) + 1,
            "has_compaction": bool(previous.get("has_compaction")) or bool(item.get("compressed")),
            "latest": item,
        }
    return {
        "events": events[-80:],
        "event_count": len(events),
        "has_compaction": compacted_count > 0,
        "compacted_count": compacted_count,
        "latest": events[-1] if events else {},
        "stages": stages,
    }


def _merge_context_budget_status(existing: Any, incoming: Any) -> dict[str, Any]:
    existing_events = list(existing.get("events") or []) if isinstance(existing, dict) else []
    incoming_events = list(incoming.get("events") or []) if isinstance(incoming, dict) else []
    return _context_budget_status([*existing_events, *incoming_events])


def _merge_artifact_refs(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = {**existing}
    for key, value in incoming.items():
        if key == "context_budget":
            merged[key] = _merge_context_budget_status(merged.get(key), value)
            continue
        if key == "auto_saved_route_assets":
            existing_assets = list(merged.get(key) or [])
            seen = {str(item.get("asset_id") or "") for item in existing_assets if isinstance(item, dict)}
            incoming_assets = value if isinstance(value, list) else []
            for item in incoming_assets:
                if not isinstance(item, dict):
                    continue
                asset_id = str(item.get("asset_id") or "")
                if asset_id and asset_id not in seen:
                    existing_assets.append(item)
                    seen.add(asset_id)
            merged[key] = existing_assets
            merged["auto_saved_route_asset_ids"] = [str(item.get("asset_id") or "") for item in existing_assets if isinstance(item, dict)]
            merged["auto_saved_route_asset_count"] = len(merged["auto_saved_route_asset_ids"])
            continue
        merged[key] = value
    return merged


def _context_budget_artifact_refs(
    stage: str,
    result: Any,
    *,
    case_id: str = "",
    suite_item_id: str = "",
) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    for step in list(getattr(result, "steps", []) or []):
        text = str(step or "").strip()
        match = _CONTEXT_BUDGET_STEP_RE.match(text)
        if match:
            compressed = match.group("status") == "compacted"
            events.append(
                {
                    "stage": stage,
                    "case_id": case_id,
                    "suite_item_id": suite_item_id,
                    "label": match.group("label"),
                    "source": "prompt",
                    "status": match.group("status"),
                    "compressed": compressed,
                    "estimated_tokens": int(match.group("estimated")),
                    "target_tokens": int(match.group("target")),
                    "hard_tokens": int(match.group("hard")),
                    "message": text,
                }
            )
            continue
        match = _GRAPH_HISTORY_COMPACTION_RE.match(text)
        if match:
            events.append(
                {
                    "stage": stage,
                    "case_id": case_id,
                    "suite_item_id": suite_item_id,
                    "label": "Planner conversation history",
                    "source": "tool_history",
                    "status": "compacted",
                    "compressed": True,
                    "original_tokens": int(match.group("original")),
                    "estimated_tokens": int(match.group("estimated")),
                    "omitted_messages": int(match.group("omitted")),
                    "kept_recent_messages": int(match.group("kept")),
                    "message": text,
                }
            )
    return {"context_budget": _context_budget_status(events)} if events else {}


def _context_budget_message_suffix(refs: dict[str, Any]) -> str:
    context_budget = refs.get("context_budget") if isinstance(refs, dict) else {}
    if not isinstance(context_budget, dict) or not context_budget.get("events"):
        return ""
    latest = context_budget.get("latest") or {}
    latest_label = str(latest.get("label") or "context")
    latest_tokens = latest.get("estimated_tokens")
    token_text = f"~{latest_tokens} tokens" if latest_tokens is not None else "unknown tokens"
    if context_budget.get("has_compaction"):
        return f" 上下文预算：已压缩；最新 {latest_label} {token_text}。"
    return f" 上下文预算：未压缩；最新 {latest_label} {token_text}。"


def _promoted_route_asset_refs_from_items(items: list[dict[str, Any]]) -> dict[str, Any]:
    if not AGENT_ROUTE_ASSET_REUSE_ENABLED:
        return {
            "auto_saved_route_assets": [],
            "auto_saved_route_asset_ids": [],
            "auto_saved_route_asset_count": 0,
        }
    assets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        asset_id = str(item.get("promoted_asset_id") or "").strip()
        if not asset_id or asset_id in seen:
            continue
        seen.add(asset_id)
        path = ""
        try:
            path = str(asset_path_for(asset_id))
        except ValueError:
            path = ""
        assets.append(
            {
                "asset_id": asset_id,
                "path": path,
                "kind": str(item.get("kind") or ""),
                "item_id": str(item.get("item_id") or ""),
                "case_id": str(item.get("case_id") or ""),
                "instruction": str(item.get("instruction") or ""),
            }
        )
    return {
        "auto_saved_route_assets": assets,
        "auto_saved_route_asset_ids": [item["asset_id"] for item in assets],
        "auto_saved_route_asset_count": len(assets),
    }


def _reuse_role_for_flow(flow: dict[str, Any] | None, *, has_pipeline_prefix: bool = False) -> str:
    if flow and flow.get("can_run_direct"):
        return "full_flow"
    if flow and flow.get("setup_action_dsl"):
        return "nearest_parent_asset"
    if has_pipeline_prefix:
        return "pipeline_prefix"
    return "new_node"


def _suite_item_requires_prior_business_state(
    suite: TestSuiteDraft | None,
    *,
    item_kind: str,
    item_id: str,
) -> bool:
    if not suite or item_kind != "draft" or not item_id:
        return False
    draft = next((candidate for candidate in suite.drafts if candidate.draft_id == item_id), None)
    return bool(draft and draft.depends_on_drafts)


def _build_full_agent_pipeline_chain(
    *,
    job_id: str,
    result: dict[str, Any],
    asset_library_path: str,
    asset_library_snapshot: dict[str, Any],
) -> dict[str, Any]:
    items = list(result.get("items") or [])
    promoted_refs = _promoted_route_asset_refs_from_items([item for item in items if isinstance(item, dict)])
    chain_items: list[dict[str, Any]] = []
    for index, item in enumerate(items, start=1):
        route_asset_ids = list(item.get("route_asset_ids") or [])
        asset_chain = _route_asset_chain_details(route_asset_ids)
        chain_items.append(
            {
                "sequence": index,
                "kind": item.get("kind", ""),
                "item_id": item.get("item_id", ""),
                "case_id": item.get("case_id", ""),
                "instruction": item.get("instruction", ""),
                "execution_path": item.get("execution_path", ""),
                "reuse_role": item.get("reuse_role", ""),
                "coverage_score": item.get("coverage_score", 0.0),
                "route_asset_ids": route_asset_ids,
                "expanded_asset_chain": asset_chain,
                "nearest_parent_asset_id": item.get("nearest_parent_asset_id", ""),
                "prepared_prefix_labels": list(item.get("prepared_prefix_labels") or []),
                "planner_success": item.get("planner_success"),
                "generator_success": item.get("generator_success"),
                "runner_success": item.get("runner_success"),
                "final_success": item.get("final_success"),
                "blocked_by_pipeline_failure": bool(item.get("blocked_by_pipeline_failure")),
                "blocked_reason": item.get("blocked_reason", ""),
                "failed_stage": item.get("failed_stage", ""),
                "failure_reason": item.get("failure_reason", ""),
                "planner_recovery_used": bool(item.get("planner_recovery_used")),
                "promoted_asset_id": item.get("promoted_asset_id", ""),
                "setup_action_dsl_step_count": item.get("setup_action_dsl_step_count", 0),
                "pipeline_segment_action_dsl_step_count": item.get("pipeline_segment_action_dsl_step_count", 0),
                "cumulative_action_dsl_step_count": item.get("cumulative_action_dsl_step_count", 0),
                "final_code_origin": item.get("final_code_origin", ""),
                "final_code_verified": bool(item.get("final_code_verified")),
                "final_generated_code_path": item.get("final_generated_code_path", ""),
                "report_path": item.get("report_path", ""),
            }
        )
    return {
        "job_id": job_id,
        "case_id": result.get("case_id", ""),
        "suite_id": result.get("suite_id", ""),
        "instruction": result.get("instruction", ""),
        "execution_mode": result.get("execution_mode", "item_runner"),
        "success": bool(result.get("success")),
        "summary": result.get("summary", ""),
        "failed_stage": result.get("failed_stage", ""),
        "failed_item_kind": result.get("failed_item_kind", ""),
        "failed_item_id": result.get("failed_item_id", ""),
        "failure_reason": result.get("failure_reason", ""),
        "asset_library_path": asset_library_path,
        "asset_library_summary": {
            "asset_count": asset_library_snapshot.get("asset_count", 0),
            "active_asset_count": asset_library_snapshot.get("active_asset_count", 0),
            "root_asset_ids": asset_library_snapshot.get("root_asset_ids", []),
            "leaf_asset_ids": asset_library_snapshot.get("leaf_asset_ids", []),
            "missing_dependency_ids": asset_library_snapshot.get("missing_dependency_ids", []),
        },
        "auto_saved_route_assets": promoted_refs["auto_saved_route_assets"],
        "auto_saved_route_asset_ids": promoted_refs["auto_saved_route_asset_ids"],
        "chain": chain_items,
        "pipeline_action_dsl_step_count": _action_dsl_step_count(str(result.get("pipeline_action_dsl") or "")),
        "pipeline_has_generated_code": bool(str(result.get("pipeline_generated_code") or "").strip()),
        "pipeline_generated_code_origin": result.get("pipeline_generated_code_origin", ""),
        "pipeline_code_verified": bool(result.get("pipeline_code_verified")),
        "pipeline_contract_gaps": list(result.get("pipeline_contract_gaps") or []),
        "pipeline_contract_recovery_attempts": list(result.get("pipeline_contract_recovery_attempts") or []),
        "pipeline_reexplored_item_ids": list(result.get("pipeline_reexplored_item_ids") or []),
        "verified_playwright_code_paths": list(result.get("verified_playwright_code_paths") or []),
        "planner_recovery_used": any(bool(item.get("planner_recovery_used")) for item in items),
    }


PIPELINE_LARGE_RESULT_FIELDS = (
    "pipeline_action_dsl",
    "pipeline_generated_code",
    "pipeline_failure_context",
)
ITEM_LARGE_RESULT_FIELDS = (
    "plan_markdown",
    "action_dsl",
    "pipeline_segment_action_dsl",
    "cumulative_action_dsl",
    "generated_code",
)


def _text_summary(value: Any, *, max_tokens: int = 600) -> str:
    text = str(value or "").strip()
    return compact_text(text, max_tokens) if text else ""


def _compact_full_agent_item(item: dict[str, Any]) -> dict[str, Any]:
    compacted = dict(item)
    for field in ITEM_LARGE_RESULT_FIELDS:
        text = str(compacted.pop(field, "") or "")
        compacted[f"{field}_available"] = bool(text.strip())
        compacted[f"{field}_chars"] = len(text)
        if text.strip():
            compacted[f"{field}_summary"] = _text_summary(text)
        if field.endswith("action_dsl"):
            compacted[f"{field}_step_count"] = _action_dsl_step_count(text)
    return compacted


def _compact_target_http_failure_mapping(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    compacted = dict(payload)
    first_source = ""
    for field in ("failure_reason", "pipeline_failure_context"):
        raw = str(compacted.get(field) or "")
        message = target_http_failure_message_zh(raw)
        if not message:
            continue
        compacted[field] = message
        first_source = first_source or raw

    for field in ("cases", "items"):
        values = compacted.get(field)
        if not isinstance(values, list):
            continue
        compacted_values: list[Any] = []
        for value in values:
            if not isinstance(value, dict):
                compacted_values.append(value)
                continue
            compacted_value, nested_source = _compact_target_http_failure_mapping(value)
            compacted_values.append(compacted_value)
            first_source = first_source or nested_source
        compacted[field] = compacted_values

    if first_source:
        details = target_http_failure_details(first_source) or {}
        if compacted.get("success") is False or compacted.get("final_success") is False:
            compacted["summary"] = target_http_failure_summary_zh(first_source)
        compacted["failure_category"] = "target_environment_http_error"
        compacted["target_http_status"] = details.get("status")
        compacted["retryable_after_environment_recovery"] = True
    return compacted, first_source


def _compact_job_result(result: dict[str, Any]) -> dict[str, Any]:
    compacted = dict(result)
    for field in PIPELINE_LARGE_RESULT_FIELDS:
        text = str(compacted.pop(field, "") or "")
        compacted[f"{field}_available"] = bool(text.strip())
        compacted[f"{field}_chars"] = len(text)
        if text.strip():
            compacted[f"{field}_summary"] = _text_summary(text)
        if field.endswith("action_dsl"):
            compacted[f"{field}_step_count"] = _action_dsl_step_count(text)

    items = compacted.get("items")
    if isinstance(items, list):
        compacted["items"] = [
            _compact_full_agent_item(item) if isinstance(item, dict) else item
            for item in items
        ]
    compacted["large_artifacts_compacted"] = True
    return compacted


def _compact_target_http_failure_job_view(state: JobState) -> JobState:
    result = state.result
    compacted_result = result
    result_source = ""
    if isinstance(result, dict):
        compacted_result, result_source = _compact_target_http_failure_mapping(result)

    error_source = str(state.error or "")
    source = error_source if target_http_failure_details(error_source) else result_source
    if not source:
        return state.model_copy(update={"result": compacted_result}) if compacted_result is not result else state

    public_message = target_http_failure_message_zh(source)
    details = target_http_failure_details(source) or {}
    artifact_refs = dict(state.artifact_refs)
    if target_http_failure_details(str(artifact_refs.get("failure_reason") or "")):
        artifact_refs["failure_reason"] = public_message
    artifact_refs.update(
        {
            "failure_category": "target_environment_http_error",
            "target_http_status": details.get("status"),
        }
    )
    events = [
        item.model_copy(update={"message": target_http_failure_message_zh(item.message)})
        if target_http_failure_details(item.message)
        else item
        for item in state.events
    ]
    return state.model_copy(
        update={
            "error": public_message,
            "result": compacted_result,
            "artifact_refs": artifact_refs,
            "events": events,
        }
    )


_INTERNAL_AUTOMATION_MESSAGE = "本次没有形成 Runner 验证通过的完整 Playwright TS；系统未发布任何候选代码。"
_INTERNAL_RECOVERY_PUBLIC_MESSAGE = "系统仍在内部恢复，本次尚未形成可交付的测试结论。"
_INTERNAL_RECOVERY_PUBLIC_STATUS = "AUTOMATION_RECOVERY_PENDING"
_TECHNICAL_EVENT_PATTERN = re.compile(
    r"locator|strict mode|dom clone|candidate|helper|playwright|healer|patch|fingerprint|"
    r"action dsl|typescript|activepage|traceback|stack trace",
    flags=re.I,
)
_INTERNAL_FAILURE_EVENT_PATTERN = re.compile(
    r"planner|generator|runner|healer|action dsl|semantic[_ -]?contract|case[_ -]?definition|"
    r"capture[_ -]?order[_ -]?number|source(?:type|ref)|evidence[_ -]?ref|prompt|上下文预算|"
    r"用例业务动作覆盖|业务对象捕获",
    flags=re.I,
)


def _public_healing_outcome(outcome: dict[str, Any]) -> dict[str, Any]:
    status = str(outcome.get("status") or "")
    if status == "PASSED":
        fields = ("status", "summary", "playwrightCode", "actionDsl", "reportPath", "evidence")
    elif status == "SUT_DEFECT":
        fields = (
            "status",
            "summary",
            "expected",
            "actual",
            "businessObjectId",
            "actionTime",
            "evidence",
            "playwrightCode",
        )
    elif status == "HUMAN_BLOCKED":
        fields = (
            "status",
            "summary",
            "reason",
            "requiredAction",
            "resumeFromStep",
            "evidence",
        )
    elif status == "INTERNAL_AUTOMATION_FAILURE":
        summary = _failure_message_with_solution(
            _INTERNAL_AUTOMATION_MESSAGE,
            raw_failure=str(outcome.get("maintenanceMessage") or outcome.get("maintenance_message") or ""),
            failed_stage="Runner/Healer",
            failure_category="internal_automation_failure",
            terminal_status=status,
        )
        return {
            "status": "INTERNAL_AUTOMATION_FAILURE",
            "summary": summary,
            "testerVisible": False,
            "internalOnly": True,
        }
    else:
        summary = _failure_message_with_solution(
            _INTERNAL_RECOVERY_PUBLIC_MESSAGE,
            raw_failure=str(outcome.get("maintenanceMessage") or outcome.get("maintenance_message") or ""),
            failed_stage="Agent",
            terminal_status=status,
        )
        return {
            "status": _INTERNAL_RECOVERY_PUBLIC_STATUS,
            "summary": summary,
            "testerVisible": False,
            "internalOnly": True,
        }
    public = {field: outcome[field] for field in fields if outcome.get(field) not in (None, "", [], {})}
    if status != "PASSED" and public.get("summary"):
        public["summary"] = _failure_message_with_solution(
            str(public["summary"]),
            raw_failure=str(
                outcome.get("actual")
                or outcome.get("reason")
                or outcome.get("requiredAction")
                or outcome.get("maintenanceMessage")
                or ""
            ),
            failed_stage="Healer",
            terminal_status=status,
        )
    return public


def _sanitize_healing_mapping(payload: dict[str, Any]) -> dict[str, Any]:
    sanitized = dict(payload)
    for field in ("items", "cases"):
        values = sanitized.get(field)
        if isinstance(values, list):
            sanitized[field] = [
                _sanitize_healing_mapping(value) if isinstance(value, dict) else value
                for value in values
            ]

    outcome = sanitized.get("healing_outcome")
    if not isinstance(outcome, dict) or not outcome:
        return sanitized
    public_outcome = _public_healing_outcome(outcome)
    status = str(public_outcome.get("status") or "INTERNAL_AUTOMATION_FAILURE")
    sanitized["healing_outcome"] = public_outcome
    sanitized["public_outcome"] = public_outcome
    sanitized["terminal_status"] = status

    repair_history = sanitized.get("repair_history")
    recovery_attempts = sanitized.get("auto_recovery_attempts")
    if isinstance(repair_history, list):
        sanitized["repair_count"] = len(repair_history)
    if isinstance(recovery_attempts, list):
        sanitized["auto_recovery_count"] = len(recovery_attempts)
    for field, replacement in (
        ("repair_history", []),
        ("healing_input", {}),
        ("immutable_manifest", {}),
        ("harness_timeline", []),
        ("repair_episode", {}),
        ("triage", {}),
        ("pipeline_triage", {}),
        ("auto_recovery_attempts", []),
        ("planner_stage_recovery_attempts", []),
        ("generator_stage_recovery_attempts", []),
        ("pipeline_contract_recovery_attempts", []),
        ("auto_recovery_stop_reason", ""),
        ("healer_skip_reason", ""),
        ("planner_retry_error", ""),
        ("planner_retry_summary", ""),
        ("generator_retry_error", ""),
        ("generator_retry_summary", ""),
        ("generator_error", ""),
        ("generator_summary", ""),
        ("pipeline_failure_context", ""),
    ):
        if field in sanitized:
            sanitized[field] = replacement

    public_summary = str(public_outcome.get("summary") or "")
    if status != "PASSED":
        sanitized["summary"] = public_summary
        for field in ("failure_reason", "runner_summary"):
            if field in sanitized:
                sanitized[field] = public_summary
        for field in ("blocked_reason", "pipeline_runner_summary"):
            if field in sanitized:
                sanitized[field] = public_summary
    if status in {_INTERNAL_RECOVERY_PUBLIC_STATUS, "INTERNAL_AUTOMATION_FAILURE", "HUMAN_BLOCKED"}:
        for field in ("report_path", "pipeline_runner_report_path"):
            if field in sanitized:
                sanitized[field] = ""
    if status in {_INTERNAL_RECOVERY_PUBLIC_STATUS, "INTERNAL_AUTOMATION_FAILURE"}:
        for field in (
            "generated_code",
            "action_dsl",
            "cumulative_action_dsl",
            "pipeline_generated_code",
            "pipeline_action_dsl",
        ):
            if field in sanitized:
                sanitized[field] = ""
    return sanitized


def _sanitize_internal_contract_mapping(payload: dict[str, Any]) -> dict[str, Any]:
    """Hide Agent-side action-contract diagnostics from remote job viewers."""

    sanitized = dict(payload)
    for field in ("items", "cases"):
        values = sanitized.get(field)
        if isinstance(values, list):
            sanitized[field] = [
                _sanitize_internal_contract_mapping(value) if isinstance(value, dict) else value
                for value in values
            ]

    status = str(sanitized.get("terminal_status") or "")
    category = str(sanitized.get("failure_category") or "")
    is_definition_validation = (
        status == "CASE_DEFINITION_VALIDATION_FAILED"
        or category == "case_definition_validation_failed"
    )
    is_internal_failure = (
        status in {"INTERNAL_AUTOMATION_FAILURE", _INTERNAL_RECOVERY_PUBLIC_STATUS}
        or category == "internal_automation_failure"
    )
    # Batch aggregation deliberately converts a definition-gate failure to
    # INTERNAL_AUTOMATION_FAILURE before it is stored in the parent result.
    # That means the old CASE_DEFINITION marker is no longer available as a
    # discriminator here, but the nested recovery audit can still contain the
    # omitted-action list, DSL, and Planner evidence.  Scrub those fields for
    # every tester-visible internal failure, not only the legacy marker.
    if not is_definition_validation and not is_internal_failure:
        return sanitized

    failure_context = _failure_context_from_mapping(
        sanitized,
        default_stage=str(sanitized.get("failed_stage") or sanitized.get("current_stage") or "Agent"),
    )
    internal_message = _failure_message_with_solution(
        _INTERNAL_AUTOMATION_MESSAGE,
        raw_failure=str(failure_context.get("raw_failure") or ""),
        failed_stage=str(failure_context.get("failed_stage") or "Agent"),
        failure_category=(
            "case_definition_validation_failed"
            if is_definition_validation
            else str(failure_context.get("failure_category") or category or "internal_automation_failure")
        ),
        terminal_status=str(failure_context.get("terminal_status") or status or "INTERNAL_AUTOMATION_FAILURE"),
        triage_category=str(failure_context.get("triage_category") or ""),
        healer_skip_reason=str(failure_context.get("healer_skip_reason") or ""),
        semantic_contract_gaps=list(failure_context.get("semantic_contract_gaps") or []),
    )

    if is_definition_validation:
        sanitized.update(
            {
                "success": False,
                "final_success": False,
                "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
                "failed_stage": "INTERNAL_AUTOMATION_FAILURE",
                "failure_category": "internal_automation_failure",
                "summary": internal_message,
                "failure_reason": internal_message,
            }
        )
    else:
        sanitized.setdefault("success", False)
        sanitized.setdefault("final_success", False)
        sanitized.setdefault("terminal_status", "INTERNAL_AUTOMATION_FAILURE")
        sanitized.setdefault("failed_stage", "INTERNAL_AUTOMATION_FAILURE")
        sanitized.setdefault("failure_category", "internal_automation_failure")
        sanitized["summary"] = internal_message
        sanitized["failure_reason"] = internal_message
    for field in (
        "semantic_contract_gaps",
        "execution_audit",
        "context_data_flow",
        "report_steps",
        "healing_input",
        "immutable_manifest",
        "harness_timeline",
        "repair_history",
        "triage",
        "action_dsl",
        "cumulative_action_dsl",
        "generated_code",
        "plan_markdown",
        "generator_error",
        "generator_summary",
        "runner_summary",
    ):
        if field in sanitized:
            sanitized[field] = [] if field in {
                "semantic_contract_gaps",
                "repair_history",
                "harness_timeline",
                "report_steps",
            } else {} if field in {
                "execution_audit",
                "context_data_flow",
                "healing_input",
                "immutable_manifest",
                "triage",
            } else ""
    for field in ("healer_skip_reason", "auto_recovery_stop_reason"):
        if field in sanitized:
            sanitized[field] = ""
    for field in ("healing_started", "healer_attempted", "generator_retry_attempted"):
        if field in sanitized:
            sanitized[field] = False
    if "healer_success" in sanitized:
        sanitized["healer_success"] = None
    if "repair_attempt_count" in sanitized:
        sanitized["repair_attempt_count"] = 0
    delivery = sanitized.get("platform_delivery")
    if isinstance(delivery, dict):
        delivery = dict(delivery)
        for field in (
            "platform_run_summary",
            "platform_run_failure_detail",
            "structured_report_steps",
        ):
            delivery.pop(field, None)
        if "reason" in delivery:
            delivery["reason"] = internal_message
        sanitized["platform_delivery"] = delivery
    sanitized["public_outcome"] = {
        "status": "INTERNAL_AUTOMATION_FAILURE",
        "summary": internal_message,
        "testerVisible": False,
        "internalOnly": True,
    }
    return sanitized


def _public_healing_job_view(state: JobState) -> JobState:
    result = state.result
    raw_result = dict(result) if isinstance(result, dict) else {}
    raw_failure_context = _failure_context_from_mapping(
        raw_result,
        default_stage=state.current_stage or state.kind,
        extra_failure=state.error,
    )
    if isinstance(result, dict):
        result = _sanitize_healing_mapping(result)
        result = _sanitize_internal_contract_mapping(result)
        result = _append_public_failure_solutions(
            result,
            default_stage=state.current_stage or state.kind,
        )
    terminal_status = ""
    if isinstance(result, dict):
        terminal_status = str(result.get("terminal_status") or "")
    internal_failure = terminal_status in {
        "INTERNAL_AUTOMATION_FAILURE",
        _INTERNAL_RECOVERY_PUBLIC_STATUS,
    } or bool(result.get("internal_recovery_pending")) if isinstance(result, dict) else False
    if not terminal_status and state.kind == "runner" and state.status in {"failed", "completed"}:
        runner_success = bool(result.get("success")) if isinstance(result, dict) else False
        internal_failure = not runner_success
    if not terminal_status and state.status == "failed" and state.kind in {
        "full_agent",
        "platform_batch",
        "suite_runner",
        "healer",
        "generator",
        "planner",
    }:
        internal_failure = True
    public_error = state.error
    if terminal_status == "PASSED":
        public_error = ""
    elif terminal_status and isinstance(result, dict):
        public_outcome = result.get("public_outcome") or result.get("healing_outcome") or {}
        if isinstance(public_outcome, dict):
            public_error = str(public_outcome.get("summary") or public_error)
    elif public_error:
        public_error = _failure_message_with_solution(
            public_error,
            raw_failure=str(raw_failure_context.get("raw_failure") or ""),
            failed_stage=str(raw_failure_context.get("failed_stage") or state.current_stage or state.kind),
            failure_category=str(raw_failure_context.get("failure_category") or ""),
            terminal_status=str(raw_failure_context.get("terminal_status") or terminal_status),
            triage_category=str(raw_failure_context.get("triage_category") or ""),
            healer_skip_reason=str(raw_failure_context.get("healer_skip_reason") or ""),
            semantic_contract_gaps=list(raw_failure_context.get("semantic_contract_gaps") or []),
        )

    internal_public_message = _failure_message_with_solution(
        _INTERNAL_AUTOMATION_MESSAGE,
        raw_failure=str(raw_failure_context.get("raw_failure") or ""),
        failed_stage=str(raw_failure_context.get("failed_stage") or state.current_stage or state.kind),
        failure_category=str(raw_failure_context.get("failure_category") or "internal_automation_failure"),
        terminal_status=str(raw_failure_context.get("terminal_status") or terminal_status or "INTERNAL_AUTOMATION_FAILURE"),
        triage_category=str(raw_failure_context.get("triage_category") or ""),
        healer_skip_reason=str(raw_failure_context.get("healer_skip_reason") or ""),
        semantic_contract_gaps=list(raw_failure_context.get("semantic_contract_gaps") or []),
    )

    events = []
    for item in state.events:
        if internal_failure and (
            _TECHNICAL_EVENT_PATTERN.search(item.message)
            or _INTERNAL_FAILURE_EVENT_PATTERN.search(item.message)
            or item.level == "error"
        ):
            events.append(item.model_copy(update={"message": internal_public_message}))
        elif _TECHNICAL_EVENT_PATTERN.search(item.message):
            events.append(
                item.model_copy(
                    update={
                        "message": _failure_message_with_solution(
                            "自动化引擎正在执行内部恢复。",
                            raw_failure=str(raw_failure_context.get("raw_failure") or ""),
                            failed_stage=str(raw_failure_context.get("failed_stage") or state.current_stage or state.kind),
                            failure_category=str(raw_failure_context.get("failure_category") or ""),
                            terminal_status=str(raw_failure_context.get("terminal_status") or terminal_status),
                            triage_category=str(raw_failure_context.get("triage_category") or ""),
                            healer_skip_reason=str(raw_failure_context.get("healer_skip_reason") or ""),
                            semantic_contract_gaps=list(raw_failure_context.get("semantic_contract_gaps") or []),
                        )
                    }
                )
            )
        elif item.level == "error":
            events.append(
                item.model_copy(
                    update={
                        "message": _failure_message_with_solution(
                            item.message,
                            raw_failure=str(raw_failure_context.get("raw_failure") or ""),
                            failed_stage=str(raw_failure_context.get("failed_stage") or state.current_stage or state.kind),
                            failure_category=str(raw_failure_context.get("failure_category") or ""),
                            terminal_status=str(raw_failure_context.get("terminal_status") or terminal_status),
                            triage_category=str(raw_failure_context.get("triage_category") or ""),
                            healer_skip_reason=str(raw_failure_context.get("healer_skip_reason") or ""),
                            semantic_contract_gaps=list(raw_failure_context.get("semantic_contract_gaps") or []),
                        )
                    }
                )
            )
        else:
            events.append(item)

    artifact_refs = {
        key: value
        for key, value in state.artifact_refs.items()
        if not any(
            marker in key.lower()
            for marker in (
                "healing_input",
                "repair_history",
                "repair_episode",
                "healing_outcome_path",
                "harness_timeline",
                "immutable_manifest",
                "triage",
                "failure_fingerprint",
                "healer_run_dir",
                "runner_run_dir",
                "failure_reason",
            )
        )
    }
    if internal_failure:
        for key in (
            "failed_stage",
            "failed_item_kind",
            "failed_item_id",
            "generator_live_verification_requested",
            "planner_live_observed",
            "planner_recovery_used",
            "auto_recovery_stage",
            "auto_recovery_cycle",
        ):
            artifact_refs.pop(key, None)
    public_report_path = str(artifact_refs.get("public_report_path") or "").strip()
    if public_report_path:
        artifact_refs["report_path"] = public_report_path
        artifact_refs["full_agent_report_path"] = public_report_path
    return state.model_copy(
        update={
            "result": result,
            "error": "" if internal_failure else public_error,
            "events": events,
            "harness_timeline": [
                item for item in state.harness_timeline if not item.internal_only
            ],
            "artifact_refs": artifact_refs,
        }
    )


def _job_result_needs_compaction(result: dict[str, Any]) -> bool:
    return any(field in result for field in PIPELINE_LARGE_RESULT_FIELDS) or isinstance(result.get("items"), list)


def _full_agent_artifact_refs(report_path: Path, result: dict[str, Any]) -> dict[str, Any]:
    public_report_path = report_path.with_name("public-report.md")
    refs: dict[str, Any] = {
        "report_path": str(report_path),
        "full_agent_report_path": str(report_path),
        "public_report_path": str(public_report_path) if public_report_path.is_file() else "",
        "pipeline_chain_path": str(result.get("pipeline_chain_path") or ""),
        "asset_library_path": str(result.get("asset_library_path") or ""),
    }
    refs.update(_promoted_route_asset_refs_from_items([item for item in list(result.get("items") or []) if isinstance(item, dict)]))
    for field in PIPELINE_LARGE_RESULT_FIELDS:
        path = str(result.get(f"{field}_path") or "")
        if path:
            refs[f"{field}_path"] = path
    for field in (
        "final_generated_code_path",
        "verified_final_generated_code_path",
        "verified_final_action_dsl_path",
        "verified_playwright_code_paths",
        "latest_playwright_code_paths",
        "verified_action_dsl_paths",
        "latest_action_dsl_paths",
        "healing_input_paths",
        "repair_history_paths",
        "healing_outcome_paths",
        "pipeline_contract_gaps",
        "pipeline_contract_recovery_attempts",
        "pipeline_reexplored_item_ids",
    ):
        value = result.get(field)
        if value:
            refs[field] = value
    return refs


def _full_agent_completion_message(base_message: str, result: dict[str, Any]) -> str:
    asset_ids = [str(item) for item in list(result.get("auto_saved_route_asset_ids") or []) if str(item).strip()]
    if not asset_ids:
        return base_message
    return f"{base_message} 已自动保存 {len(asset_ids)} 个通过共享路径为全局节点：{', '.join(asset_ids)}。"


def _full_agent_kind_zh(kind: str) -> str:
    return {
        "case": "用例",
        "direct_case": "直接用例",
        "route": "共享路径",
        "draft": "草案用例",
    }.get(kind, kind or "用例")


def _full_agent_execution_path_zh(path: str) -> str:
    return {
        "route_asset_direct_runner": "复用全局节点，直接运行 Runner",
        "planner_generator_runner": "Planner + Generator + Runner",
        "route_asset_pipeline_segment": "复用全局节点流水线片段",
        "planner_generator_pipeline_segment": "Planner/Generator 生成增量流水线片段",
    }.get(path, path or "未知")


def _full_agent_tri_state_zh(value: Any) -> str:
    if value is None:
        return "未运行"
    return "成功" if bool(value) else "失败"


def _full_agent_final_outcome_zh(item: dict[str, Any]) -> str:
    if item.get("blocked_by_pipeline_failure"):
        return "未执行（套件流水线失败，未单独执行）"
    value = item.get("final_success")
    if value is True:
        return "通过"
    if value is False:
        return "未通过"
    return "未执行"


def _suite_pipeline_failure_block_reason(final_runner: RunnerResult) -> str:
    summary = final_runner.summary or final_runner.error or "Runner 未通过。"
    return (
        "套件流水线只执行了一次累计 Runner，Runner 未通过，因此无法证明该执行项已通过；"
        "系统不会把这次流水线失败写成该执行项的独立失败。请查看流水线 Runner 报告定位实际失败步骤。"
        f"Runner 摘要：{summary}"
    )


def _full_agent_stage_failure_item(
    *,
    item_kind: str,
    item_id: str = "",
    case_id: str,
    instruction: str,
    execution_path: str,
    reuse_role: str = "",
    route_asset_ids: list[str] | None = None,
    nearest_parent_asset_id: str = "",
    coverage_score: float = 0.0,
    planner: PlannerRunResult | None = None,
    generator: GeneratedTestResult | None = None,
    failed_stage: str,
    reason: str,
    plan_markdown: str = "",
    action_dsl: str = "",
    generated_code: str = "",
    setup_action_dsl: str = "",
    cumulative_action_dsl: str = "",
    semantic_contract_gaps: list[str] | None = None,
    planner_stage_recovery_attempts: list[dict[str, Any]] | None = None,
    generator_stage_recovery_attempts: list[dict[str, Any]] | None = None,
    failure_category: str = "",
    terminal_status: str = "",
) -> dict[str, Any]:
    effective_cumulative_dsl = cumulative_action_dsl or action_dsl
    return {
        "kind": item_kind,
        "item_id": item_id,
        "case_id": case_id,
        "instruction": instruction,
        "execution_path": execution_path,
        "reuse_role": reuse_role,
        "route_asset_ids": list(route_asset_ids or []),
        "nearest_parent_asset_id": nearest_parent_asset_id,
        "coverage_score": coverage_score,
        "planner_success": planner.success if planner else None,
        "planner_recovery_used": _planner_recovery_used(planner),
        "planner_retry_attempted": False,
        "planner_retry_success": None,
        "planner_retry_summary": "",
        "planner_retry_error": "",
        "planner_stage_recovery_attempts": list(planner_stage_recovery_attempts or []),
        "generator_success": generator.success if generator else None,
        "generator_summary": generator.summary if generator else "",
        "generator_error": generator.error if generator else "",
        "generator_retry_attempted": False,
        "generator_retry_success": None,
        "generator_retry_summary": "",
        "generator_retry_error": "",
        "generator_stage_recovery_attempts": list(generator_stage_recovery_attempts or []),
        "runner_success": None,
        "healer_success": None,
        "healer_attempted": False,
        "healer_skip_reason": f"{failed_stage} 阶段失败，Runner 未启动。",
        "triage": {},
        "rerun_success": None,
        "final_success": False,
        "blocked_by_pipeline_failure": False,
        "blocked_reason": "",
        "failed_stage": failed_stage,
        "failure_reason": reason,
        "failure_category": failure_category,
        "terminal_status": terminal_status,
        "semantic_contract_gaps": list(semantic_contract_gaps or []),
        "report_path": "",
        "runner_summary": "",
        "promoted_asset_id": "",
        "plan_markdown": plan_markdown,
        "action_dsl": effective_cumulative_dsl,
        "pipeline_segment_label": "",
        "pipeline_segment_action_dsl": action_dsl,
        "cumulative_action_dsl": effective_cumulative_dsl,
        "generated_code": generated_code,
        "final_code_origin": "action_dsl" if generated_code and effective_cumulative_dsl else "",
        "final_code_verified": False,
        "setup_action_dsl_step_count": _action_dsl_step_count(setup_action_dsl),
        "pipeline_segment_action_dsl_step_count": _action_dsl_step_count(action_dsl),
        "cumulative_action_dsl_step_count": _action_dsl_step_count(effective_cumulative_dsl),
    }


def _full_agent_result_failure_fields(items: list[dict[str, Any]]) -> dict[str, str]:
    for item in items:
        if not (item.get("failed_stage") or item.get("failure_reason") or item.get("final_success") is False):
            continue
        failed_stage = str(item.get("failed_stage") or "")
        if not failed_stage and item.get("final_success") is False:
            failed_stage = "Runner"
        reason = str(
            item.get("failure_reason")
            or item.get("runner_summary")
            or item.get("generator_error")
            or item.get("blocked_reason")
            or ""
        )
        return {
            "failed_stage": failed_stage,
            "failed_item_kind": str(item.get("kind") or ""),
            "failed_item_id": str(item.get("item_id") or item.get("case_id") or ""),
            "failure_reason": reason,
            "failure_category": str(item.get("failure_category") or ""),
            "terminal_status": str(item.get("terminal_status") or ""),
        }
    return {
        "failed_stage": "",
        "failed_item_kind": "",
        "failed_item_id": "",
        "failure_reason": "",
        "failure_category": "",
        "terminal_status": "",
    }


def _platform_case_recovery_audit(result: dict[str, Any]) -> dict[str, Any]:
    """Keep a compact Healer audit after platform transient cleanup.

    The platform batch result intentionally excludes generated source and local
    artifacts.  It must not also exclude the stage outcome: callers need to
    distinguish "Healer was not needed", "Healer was skipped", and "Healer
    attempted a repair but Runner still failed".
    """

    items = [candidate for candidate in list(result.get("items") or []) if isinstance(candidate, dict)]
    item = next((candidate for candidate in items if candidate.get("final_success") is False), items[0] if items else {})
    return {
        "healing_started": bool(item.get("healing_started")),
        "healer_attempted": bool(item.get("healer_attempted")),
        "healer_success": item.get("healer_success"),
        "healer_skip_reason": str(item.get("healer_skip_reason") or ""),
        "generator_retry_attempted": bool(item.get("generator_retry_attempted")),
        "auto_recovery_stop_reason": str(item.get("auto_recovery_stop_reason") or ""),
        "proposal_attempts": list(item.get("proposal_attempts") or []),
        "proposal_rejections": list(item.get("proposal_rejections") or []),
        "runner_candidate_count": int(item.get("runner_candidate_count") or 0),
        "recovery_elapsed_seconds": float(item.get("recovery_elapsed_seconds") or 0.0),
        "repair_attempt_count": len(list(item.get("repair_history") or [])),
        "context_data_flow": dict(item.get("context_data_flow") or {}),
        "semantic_contract_gaps": list(item.get("semantic_contract_gaps") or []),
        "report_steps": list(item.get("report_steps") or []),
        "execution_audit": dict(item.get("execution_audit") or {}),
    }


_PUBLIC_FAILURE_TYPE_LABELS = {
    "LOCATOR_NOT_FOUND": "未找到目标控件",
    "LOCATOR_HIDDEN": "目标控件存在但不可见",
    "LOCATOR_AMBIGUOUS": "找到多个同名控件，无法安全选择",
    "LOCATOR_WRONG_CANDIDATE": "定位到了错误的候选控件",
    "TEXT_ALIAS_MISMATCH": "找到目标区域但没有匹配的操作按钮",
    "ELEMENT_DISABLED": "找到目标控件但当前不可用",
    "STALE_ELEMENT": "目标控件在页面更新后失效",
    "TABLE_COLUMN_NOT_FOUND": "未找到表格字段",
    "TABLE_ROW_NOT_FOUND": "未找到符合条件的表格记录",
    "POSTCONDITION_FAILED": "操作后的预期结果未出现",
    "NAVIGATION_NOT_COMPLETED": "点击后未完成页面跳转",
    "PRECONDITION_NOT_MET": "执行操作所需的页面前置状态未满足",
    "PORTAL_SELECTION_REQUIRED": "登录后尚未选择目标门户",
    "AUTH_STATE_NOT_READY": "登录或会话尚未就绪",
    "NEW_PAGE_NOT_CAPTURED": "新页面或弹窗未被捕获",
    "OVERLAY_BLOCKING": "页面遮罩阻止了点击",
    "BUSINESS_CONTEXT_MISSING": "没有取得用例要求的已有业务值",
}

_PUBLIC_FAILURE_STAGE_LABELS = {
    "click_sidebar_item": "点击侧边栏菜单",
    "expand_sidebar_group": "展开侧边栏菜单",
    "expand_sidebar_group_postcondition": "确认侧边栏子菜单已展开",
    "click_menu_item": "点击菜单项",
    "click_table_row_action_row": "定位表格记录",
    "click_table_row_action_column": "定位表格字段",
    "click_table_row_action_button": "点击表格行操作按钮",
    "click_text_and_maybe_switch_page": "点击页面文本并切换页面",
    "expectPageOrPanelContains": "检查页面或弹窗内容",
    "expect_page_or_panel_contains": "检查页面或弹窗内容",
    "expectModalOpen": "检查弹窗或抽屉已打开",
    "expectModalClosed": "检查弹窗或抽屉已关闭",
    "searchByLabel": "按字段搜索",
    "search_fill": "填写筛选字段",
    "search_result": "检查筛选结果",
    "business_value_contract": "获取已有业务值",
    "searchAndSelectResult": "搜索并选择结果",
    "loginWithFields": "登录",
}


def _public_failure_text(value: Any, *, limit: int = 240) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple, set)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    text = redact_sensitive_text(str(value or ""))
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    text = re.sub(r"\s+", " ", text).strip(" `\"'“”‘’")
    return text[:limit]


def _public_failure_diagnostics(raw_failure: str) -> list[dict[str, Any]]:
    """Read Runner diagnostics without exposing the raw Runner dossier."""

    safe_failure = redact_sensitive_text(raw_failure or "")
    decoder = json.JSONDecoder()
    values: list[dict[str, Any]] = []
    markers = (
        "Runner structured failure diagnostics:",
        "AGENT_RUNNER_DIAGNOSTIC:",
        "Runner structured failure:",
    )
    for marker in markers:
        cursor = 0
        while True:
            marker_index = safe_failure.find(marker, cursor)
            if marker_index < 0:
                break
            payload = safe_failure[marker_index + len(marker) :].lstrip()
            try:
                value, consumed = decoder.raw_decode(payload)
            except (json.JSONDecodeError, TypeError):
                cursor = marker_index + len(marker)
                continue
            cursor = marker_index + len(marker) + consumed
            candidates = value if isinstance(value, list) else [value]
            values.extend(item for item in candidates if isinstance(item, dict))

    # A few older Runner reports contain the diagnostic object without one of
    # the explicit markers.  Only inspect objects that carry failure_type so
    # nested candidate details cannot become the primary diagnostic.
    if not values:
        for match in re.finditer(r'\{\s*"failure_type"\s*:', safe_failure):
            try:
                value, _ = decoder.raw_decode(safe_failure[match.start() :])
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(value, dict):
                values.append(value)

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value in values:
        key = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            result.append(value)
    return result


def _public_failure_mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _public_failure_field(mapping: dict[str, Any], *names: str) -> Any:
    for name in names:
        value = mapping.get(name)
        if value not in (None, "", [], {}):
            return value
    return None


def _public_failure_target(diagnostic: dict[str, Any]) -> str:
    semantic = _public_failure_mapping(
        _public_failure_field(diagnostic, "semantic_target", "semanticTarget")
    )
    accepted_names = _public_failure_field(semantic, "accepted_names", "acceptedNames")
    if isinstance(accepted_names, list):
        names = [_public_failure_text(item, limit=80) for item in accepted_names if _public_failure_text(item)]
        if names:
            return " / ".join(dict.fromkeys(names))
    for key in (
        "name",
        "target_name",
        "targetName",
        "portalName",
        "searchLabel",
        "tableHint",
        "action",
        "label",
        "text",
        "title",
        "column",
        "action_text",
        "actionText",
        "semantic_action",
        "semanticAction",
        "key",
    ):
        value = _public_failure_field(semantic, key)
        if value not in (None, "", [], {}):
            return _public_failure_text(value, limit=120)
    return "目标控件"


def _public_failure_candidates(diagnostic: dict[str, Any], *, limit: int = 4) -> list[str]:
    raw_candidates = _public_failure_field(diagnostic, "candidates")
    if not isinstance(raw_candidates, list):
        raw_candidates = []
    names: list[str] = []
    for candidate in raw_candidates:
        candidate_map = _public_failure_mapping(candidate)
        value = _public_failure_field(candidate_map, "accessibleName", "accessible_name", "text", "description")
        name = _public_failure_text(value, limit=100)
        if name and name not in names:
            names.append(name)
        if len(names) >= limit:
            break
    return names


def _public_failure_stage(diagnostic: dict[str, Any]) -> str:
    stage = _public_failure_text(
        _public_failure_field(diagnostic, "failure_stage", "failureStage") or "当前步骤",
        limit=100,
    )
    if stage.casefold().startswith("execution_context_guard:"):
        action = stage.split(":", 1)[1].strip() or "业务操作"
        return f"恢复执行前置状态（{action}）"
    return _PUBLIC_FAILURE_STAGE_LABELS.get(stage, stage)


def _public_visible_columns(message: str) -> tuple[str, str]:
    match = re.search(
        r"Target table column\(s\) not found:\s*(?P<missing>[^.]+)\.\s*"
        r"Available visible columns:\s*(?P<available>[^.]+)",
        message,
        flags=re.IGNORECASE,
    )
    if not match:
        return "", ""
    missing = _public_failure_text(match.group("missing"), limit=180)
    available = _public_failure_text(match.group("available"), limit=240)
    if available.casefold() == "(none)":
        available = "没有识别到可见字段"
    return missing, available


def _public_expected_text(safe_failure: str) -> str:
    patterns = (
        r"Expected page, dialog, drawer, or content panel to contain:\s*([^\r\n]+)",
        r"Expected modal or drawer containing\s*[\"']([^\"']+)[\"']\s*to be visible",
        r"Expected modal or drawer containing\s*[\"']([^\"']+)[\"']\s*to be closed",
    )
    for pattern in patterns:
        match = re.search(pattern, safe_failure, flags=re.IGNORECASE)
        if match:
            return _public_failure_text(match.group(1), limit=180)
    return ""


def _public_actual_text(safe_failure: str) -> str:
    for pattern in (
        r"(?:Received|Actual|实际)\s*[:：]\s*([^\r\n]+)",
        r"received string\s*[:：]?\s*([^\r\n]+)",
    ):
        match = re.search(pattern, safe_failure, flags=re.IGNORECASE)
        if match:
            return _public_failure_text(match.group(1), limit=180)
    return ""


def _platform_run_failure_detail(report: dict[str, Any], fallback: str = "") -> str:
    details: list[str] = []

    def add(value: object) -> None:
        text = str(value or "").strip()
        if text and text not in details:
            details.append(text)

    for key in ("assertionFailures", "assertion_failures"):
        failures = report.get(key)
        if not isinstance(failures, list):
            continue
        for failure in failures:
            if isinstance(failure, dict):
                add(failure.get("message") or failure.get("technicalDetail") or failure.get("actualResult"))
            else:
                add(failure)

    native_report = report.get("report") if isinstance(report.get("report"), dict) else {}
    native_failures = native_report.get("failures") if isinstance(native_report, dict) else []
    if isinstance(native_failures, list):
        for failure in native_failures:
            if isinstance(failure, dict):
                add(failure.get("technicalDetail") or failure.get("actualResult") or failure.get("conclusion"))

    add(report.get("runtimeErrorMessage") or report.get("runtime_error_message"))
    logs = str(report.get("logs") or "").strip()
    if logs and not details:
        add(logs[-12000:])
    add(report.get("summary"))
    add(fallback)
    return "\n".join(details)


def _public_page_context(diagnostic: dict[str, Any]) -> str:
    url = _public_failure_text(_public_failure_field(diagnostic, "current_url", "currentUrl"), limit=180)
    title = _public_failure_text(_public_failure_field(diagnostic, "page_title", "pageTitle"), limit=120)
    if title and url:
        return f"当前页面为“{title}”（{url}）"
    if title:
        return f"当前页面为“{title}”"
    if url:
        return f"当前地址为 {url}"
    return "当前页面信息不足"


def _public_platform_failure_message(raw_failure: str = "", healer_skip_reason: str = "") -> str:
    safe_failure = redact_sensitive_text(raw_failure or "")
    if (
        not _public_failure_diagnostics(safe_failure)
        and (
        "case_definition_validation_failed" in safe_failure.casefold()
        or "case_definition_conflict" in safe_failure.casefold()
        or "CASE_DEFINITION_CONFLICT" in safe_failure
        or "semantic_contract_gaps" in safe_failure.casefold()
        or "用例业务动作覆盖校验失败" in safe_failure
        )
    ):
        return _failure_message_with_solution(
            _INTERNAL_AUTOMATION_MESSAGE,
            raw_failure=safe_failure,
            failure_category="case_definition_validation_failed",
        )
    if "失败原因：" in safe_failure and "建议检查：" in safe_failure:
        return _public_failure_text(safe_failure, limit=1200)

    runtime_error = re.search(
        r"(?P<kind>ReferenceError|TypeError|SyntaxError):\s*(?P<message>[^\r\n]+)",
        safe_failure,
        flags=re.IGNORECASE,
    )
    if runtime_error:
        kind = runtime_error.group("kind")
        message = _public_failure_text(runtime_error.group("message"), limit=260)
        return (
            f"失败原因：生成的自动化代码在 Runner 执行时发生 {kind}：{message}。 "
            "建议检查：这是自动化实现或平台单文件打包依赖问题，不是网站缺少按钮或字段；"
            "请检查报错行引用的 helper 是否已定义并被打入平台自包含源码，再重新运行该用例。"
        )

    diagnostics = _public_failure_diagnostics(safe_failure)
    diagnostic = diagnostics[0] if diagnostics else {}
    failure_type = _public_failure_text(
        _public_failure_field(diagnostic, "failure_type", "failureType"),
        limit=80,
    ).upper()
    stage = _public_failure_stage(diagnostic)
    target = _public_failure_target(diagnostic)
    message = _public_failure_text(_public_failure_field(diagnostic, "message"), limit=320)
    context = _public_page_context(diagnostic) if diagnostic else "当前页面信息不足"
    candidates = _public_failure_candidates(diagnostic)
    candidate_hint = f"页面检测到的候选控件：{', '.join(candidates)}。" if candidates else "页面没有提供可用的候选控件。"

    if failure_type == "LOCATOR_NOT_FOUND":
        reason = f"在“{stage}”步骤未找到要操作的控件“{target}”；{context}。"
        suggestion = (
            f"先核对用例步骤/描述中的名称“{target}”是否与页面实际名称一致，并确认已进入正确门户、父菜单已展开；"
            "如果页面确实有该控件，再检查父菜单/弹窗/iframe 定位范围、页面加载等待和账号权限；"
            "如果页面根本没有该控件，应优先确认网站版本或权限，再修正用例中的按钮/字段描述。"
        )
    elif failure_type == "LOCATOR_HIDDEN":
        reason = f"找到了与“{target}”匹配的控件，但它们都不可见；{context}。"
        suggestion = (
            "检查菜单是否尚未展开、弹窗/遮罩是否覆盖、控件是否在折叠区域或 iframe 中；"
            "确认页面加载完成后再重试，避免只增加超时。"
        )
    elif failure_type == "ELEMENT_DISABLED":
        reason = f"找到了“{target}”，但该按钮/控件当前处于禁用状态；{context}。"
        suggestion = "检查该控件要求的前置选择、必填字段、账号权限和网络请求是否完成；前置条件满足仍禁用时，再核对网站功能。"
    elif failure_type == "LOCATOR_AMBIGUOUS":
        count = _public_failure_field(diagnostic, "candidate_count", "candidateCount") or len(candidates)
        reason = f"页面上发现 {count} 个可能代表“{target}”的同名控件，系统拒绝按 DOM 顺序猜测；{context}。"
        suggestion = (
            "核对目标所在的父菜单、弹窗或内容区域，并补充准确角色/父级/精确文本；"
            "如果同名控件本应只有一个，检查网站是否重复渲染或用例是否写错了区域。"
        )
        if candidates:
            reason += candidate_hint
    elif failure_type in {"LOCATOR_WRONG_CANDIDATE", "STALE_ELEMENT"}:
        reason = f"步骤尝试操作“{target}”时，定位对象不是当前有效控件（{message or '页面状态已发生变化'}）；{context}。"
        suggestion = "检查页面是否在定位后刷新或切换了弹窗/页面，改为在当前页面状态重新定位；同时确认用例目标没有指向旧页面元素。"
    elif failure_type == "TEXT_ALIAS_MISMATCH":
        reason = f"已找到目标数据区域，但没有找到与业务操作对应的按钮（期望操作：{target}）；{context}。"
        suggestion = (
            "检查页面实际按钮文案（例如“查看”“详情”“查看详情”）与用例描述是否一致；"
            "如果实际按钮存在但名称不同，确认语义别名；如果按钮确实缺失，检查网站页面功能、权限或数据行状态。"
        )
        if candidates:
            reason += candidate_hint
    elif failure_type == "TABLE_COLUMN_NOT_FOUND":
        missing, available = _public_visible_columns(message)
        missing = missing or target
        reason = f"未找到表格字段“{missing}”；页面当前可见字段为“{available or '未知'}”。"
        suggestion = (
            "核对用例描述中的字段名与页面表头是否一致（包括简称、换行和别名）；"
            "若页面确有该字段，再检查当前表格/分页/权限；若页面表头本身没有该字段，应确认网站版本或修正用例字段描述。"
        )
    elif failure_type == "TABLE_ROW_NOT_FOUND":
        reason = f"没有找到符合条件的表格记录或其操作按钮（{message or target}）；{context}。"
        suggestion = "检查查询条件、业务数据、分页/排序和当前账号权限；若记录应当存在但页面没有，优先核对网站数据与接口响应，再检查用例条件。"
    elif failure_type == "POSTCONDITION_FAILED":
        expected = _public_expected_text(safe_failure) or target
        actual = _public_actual_text(safe_failure) or "当前页面未找到该内容"
        reason = f"操作已经执行，但结果不符合预期。预期：页面出现“{expected}”；实际：{actual}；{context}。"
        if any(
            marker in safe_failure.casefold()
            for marker in ("detail_presentation_mismatch", "postcondition_oracle_gap", "详情页", "查看详情")
        ):
            suggestion = (
                "详情断言应使用详情页标题、详情正文或已观察的详情 URL；不要把“查看详情/查看/详情”等操作按钮文案当作详情内容。"
                "同时确认点击确实触发了目标请求或页面切换，并在当前活动页面上重新定位断言范围。"
            )
        else:
            suggestion = (
                "先确认点击是否真的触发了目标请求或页面状态变化；若请求/跳转已成功但实际内容仍缺失，优先检查网站功能或返回数据；"
                "若页面停留原处或实际文案不同，再检查用例步骤、预期文字、弹窗/iframe 范围和等待条件。"
            )
    elif failure_type == "NAVIGATION_NOT_COMPLETED":
        reason = f"点击或恢复操作后没有进入预期页面/业务状态；{context}。"
        suggestion = "检查目标按钮是否真的可点击、目标路由/页面名称是否写对、是否有新标签页或弹窗需要切换，并确认导航等待条件与实际网站一致。"
    elif failure_type == "PRECONDITION_NOT_MET":
        reason = f"执行“{target}”前，当前页面缺少所需的菜单、搜索框或表格区域；{context}。"
        suggestion = "先确认登录后的门户选择和页面导航已完成；如果页面确实不是目标业务页，检查前置步骤；如果已在目标页，检查网站加载、权限或页面结构变化。"
    elif failure_type == "PORTAL_SELECTION_REQUIRED":
        reason = f"登录已完成，但尚未选择目标门户，后续步骤无法找到“{target}”。"
        suggestion = (
            "确认用例前置条件或 Planner 证据包含进入目标入口/工作区，并检查账号当前可见的候选名称；"
            "页面没有目标候选时核对账号权限、用例描述与实时页面 Evidence。"
        )
    elif failure_type == "AUTH_STATE_NOT_READY":
        reason = f"执行“{target}”时页面仍处于登录/会话未就绪状态；{context}。"
        suggestion = "检查账号、密码、验证码、权限和会话是否有效；确认前置登录步骤确实进入目标门户后再判断业务控件是否存在。"
    elif failure_type == "AUTH_STATE_EXPIRED":
        reason = f"执行“{target}”时保存的登录会话已经失效；{context}。"
        suggestion = "重新建立受支持的登录会话并确认进入目标门户；不要把会话失效误判为业务按钮不存在。"
    elif failure_type == "NEW_PAGE_NOT_CAPTURED":
        reason = f"点击后打开的新页面或弹窗没有被捕获，无法继续检查“{target}”。"
        suggestion = "检查网站是否通过新标签页、浏览器弹窗或 iframe 打开内容，并确认用例等待/切换到了实际活动页面。"
    elif failure_type == "OVERLAY_BLOCKING":
        reason = f"目标“{target}”被弹窗、遮罩或其他浮层拦截，点击没有到达目标控件。"
        suggestion = "先关闭阻塞性弹窗并确认页面处于可交互状态；若浮层是网站正常流程，补充对应前置步骤而不是强制点击。"
    elif failure_type == "BUSINESS_CONTEXT_MISSING":
        reason = f"用例要求“{target}”使用页面中已存在的业务值，但系统没有取得该字段的真实非空值、页面来源或匹配结果证据。"
        suggestion = (
            "先确认目标页面的列表/表格确实存在可用记录，并核对步骤中的字段名称；系统应由 Planner 读取编号、姓名、ID、编码等真实值，"
            "不能改用环境变量、空字符串、固定行或猜测值。若该字段本来就要测试空值，请在步骤中明确写“留空/清空/输入空值”。"
        )
    elif failure_type:
        reason = f"Runner 在“{stage}”步骤失败：{message or _PUBLIC_FAILURE_TYPE_LABELS.get(failure_type, failure_type)}。"
        suggestion = "先查看截图、页面快照和 Trace，确认是网站状态/权限问题，还是用例描述中的控件或预期不存在，再决定修正环境或用例。"
    elif _public_expected_text(safe_failure):
        expected = _public_expected_text(safe_failure)
        reason = f"已进入目标页面，但没有识别到预期内容“{expected}”。"
        suggestion = "核对页面实际文字、弹窗/iframe 范围和用例预期；若实际功能未返回该内容，检查网站请求和业务数据。"
    elif "Unbounded local TypeScript rewrite" in healer_skip_reason:
        return _failure_message_with_solution(
            "自动修复返回了超出安全范围的整段代码重写，系统未采用。",
            raw_failure=healer_skip_reason,
            failed_stage="Healer",
        )
    elif safe_failure:
        lines = [line.strip() for line in safe_failure.splitlines() if line.strip()]
        technical_headers = (
            "runner success:",
            "runner error:",
            "runner summary:",
            "runner stdout",
            "runner stderr",
            "runner structured",
            "structuredrunnererror",
            "stack at ",
            "traceback",
        )
        technical_fragments = (
            "structuredrunnererror",
            "runner structured failure",
            "expect(locator)",
            ".spec.ts",
            "tests/helpers",
            "stack at ",
            "traceback",
        )
        def is_public_headline(line: str) -> bool:
            lower_line = line.casefold()
            return not lower_line.startswith(technical_headers) and not any(
                fragment in lower_line for fragment in technical_fragments
            )
        headline_line = next(
            (
                line
                for line in lines
                if any(marker in line.casefold() for marker in ("error", "failed", "timeout", "could not", "expected", "not found"))
                and is_public_headline(line)
            ),
            next(
                (
                    line
                    for line in lines
                    if is_public_headline(line)
                ),
                "Runner 未通过",
            ),
        )
        if not is_public_headline(headline_line):
            headline_line = "Runner 未提供可公开的具体业务错误。"
        headline = _public_failure_text(headline_line, limit=220)
        reason = f"自动化在 Runner 阶段未通过，现有证据未能确定具体控件：{headline}。"
        suggestion = (
            "该结果属于 Agent 内部自动化未收敛，不能要求测试人员查看报告后人工修复；"
            "系统必须依据已捕获的活动页、快照和 Trace 将问题重新路由到 Planner、Generator 或 Healer，且不得发布未验证代码。"
        )
    else:
        return _failure_message_with_solution(
            "Agent 内部自动化未收敛，系统未发布未通过 Runner 验证的代码。",
            raw_failure=safe_failure,
            healer_skip_reason=healer_skip_reason,
            failed_stage="Runner",
        )

    return f"失败原因：{reason} 建议检查：{suggestion}"


_FAILURE_SOLUTION_MARKERS = ("解决建议：", "建议检查：", "建议处理：")
_FAILURE_MAPPING_TEXT_FIELDS = (
    "failure_reason",
    "error",
    "runner_summary",
    "pipeline_runner_summary",
    "pipeline_failure_context",
    "blocked_reason",
    "generator_error",
    "generator_summary",
    "planner_retry_error",
    "generator_retry_error",
    "planner_retry_summary",
    "healer_skip_reason",
    "summary",
)


def _failure_context_value(value: Any, *, limit: int = 12000) -> str:
    if value in (None, "", [], {}):
        return ""
    if isinstance(value, (dict, list, tuple, set)):
        value = json.dumps(value, ensure_ascii=False, default=str)
    return redact_sensitive_text(str(value)).strip()[:limit]


def _failure_context_from_mapping(
    payload: dict[str, Any] | None,
    *,
    default_stage: str = "",
    extra_failure: str = "",
) -> dict[str, Any]:
    """Extract safe failure signals before internal diagnostics are scrubbed.

    The public result must not expose the Agent's internal dossier, but it can
    still expose a useful remediation.  This function deliberately keeps only
    bounded, redacted text and categorical fields used by the advice mapper.
    """

    mapping = payload if isinstance(payload, dict) else {}
    children: list[dict[str, Any]] = []
    for field in ("items", "cases"):
        values = mapping.get(field)
        if not isinstance(values, list):
            continue
        children.extend(
            value
            for value in values
            if isinstance(value, dict)
            and (
                value.get("success") is False
                or value.get("final_success") is False
                or str(value.get("terminal_status") or "").upper()
                in {"INTERNAL_AUTOMATION_FAILURE", "HUMAN_BLOCKED", "SUT_DEFECT"}
            )
        )
    child_context = (
        _failure_context_from_mapping(children[0], default_stage=default_stage)
        if children
        else {}
    )

    own_stage = _failure_context_value(
        mapping.get("failed_stage") or mapping.get("current_stage") or default_stage,
        limit=120,
    )
    child_stage = str(child_context.get("failed_stage") or "").strip()
    if child_stage and own_stage.casefold() in {
        "platform_batch",
        "full_agent",
        "suite_runner",
        "internal_automation_failure",
    }:
        own_stage = child_stage

    own_category = _failure_context_value(mapping.get("failure_category"), limit=120)
    own_terminal = _failure_context_value(
        mapping.get("terminal_status") or mapping.get("status"),
        limit=120,
    )
    own_triage_category = ""
    raw_parts: list[str] = []
    if extra_failure:
        raw_parts.append(_failure_context_value(extra_failure))
    for field in _FAILURE_MAPPING_TEXT_FIELDS:
        value = _failure_context_value(mapping.get(field))
        if value:
            raw_parts.append(value)

    for field in ("execution_audit", "healing_outcome", "public_outcome"):
        nested = mapping.get(field)
        if not isinstance(nested, dict):
            continue
        for nested_field in (
            "raw_runner_failure",
            "maintenanceMessage",
            "maintenance_message",
            "actual",
            "summary",
            "requiredAction",
            "required_action",
        ):
            value = _failure_context_value(nested.get(nested_field))
            if value:
                raw_parts.append(value)

    for field in ("triage", "pipeline_triage"):
        triage = mapping.get(field)
        if not isinstance(triage, dict):
            continue
        category = _failure_context_value(triage.get("category"), limit=120)
        if category and not own_triage_category:
            own_triage_category = category
        for nested_field in ("category", "normalized_category", "summary", "reasons"):
            value = _failure_context_value(triage.get(nested_field))
            if value:
                raw_parts.append(value)

    for field in ("internal_recovery_category", "closed_loop_blocked_reason", "closed_loop_stop_reason"):
        value = _failure_context_value(mapping.get(field), limit=160)
        if value:
            raw_parts.append(value)

    gaps = mapping.get("semantic_contract_gaps")
    if isinstance(gaps, list) and gaps:
        raw_parts.append("semantic_contract_gaps: " + _failure_context_value(gaps))
    conflicts = mapping.get("definition_conflicts")
    if isinstance(conflicts, list) and conflicts:
        raw_parts.append("case_definition_conflict: " + _failure_context_value(conflicts))

    child_raw = str(child_context.get("raw_failure") or "").strip()
    if child_raw:
        raw_parts.insert(0, child_raw)
    raw_failure = "\n".join(dict.fromkeys(part for part in raw_parts if part))[:30000]

    child_category = str(child_context.get("failure_category") or "").strip()
    if child_category and own_category.casefold() in {"", "internal_automation_failure"}:
        own_category = child_category
    child_triage = str(child_context.get("triage_category") or "").strip()
    if child_triage and not own_triage_category:
        own_triage_category = child_triage
    child_terminal = str(child_context.get("terminal_status") or "").strip()
    if child_terminal and own_terminal.casefold() in {"", "internal_automation_failure"}:
        own_terminal = child_terminal

    return {
        "raw_failure": raw_failure,
        "failed_stage": own_stage,
        "failure_category": own_category,
        "terminal_status": own_terminal,
        "triage_category": own_triage_category,
        "healer_skip_reason": _failure_context_value(mapping.get("healer_skip_reason")),
        "semantic_contract_gaps": gaps if isinstance(gaps, list) else [],
    }


def _extract_failure_solution(message: str) -> str:
    text = str(message or "")
    for marker in _FAILURE_SOLUTION_MARKERS:
        if marker in text:
            value = text.split(marker, 1)[1].strip()
            if value:
                return value[:1600]
    return ""


def _failure_solution_for_context(
    *,
    raw_failure: str = "",
    failed_stage: str = "",
    failure_category: str = "",
    terminal_status: str = "",
    triage_category: str = "",
    healer_skip_reason: str = "",
    semantic_contract_gaps: list[Any] | None = None,
) -> str:
    safe_failure = redact_sensitive_text(raw_failure or "")
    corpus = " ".join(
        part
        for part in (
            safe_failure,
            failed_stage,
            failure_category,
            terminal_status,
            triage_category,
            healer_skip_reason,
            _failure_context_value(semantic_contract_gaps),
        )
        if part
    ).casefold()
    category = f"{failure_category} {triage_category} {terminal_status}".casefold()
    stage = str(failed_stage or "").casefold()

    # Preserve the more specific Runner explanation whenever structured
    # diagnostics are available.  It already contains a redacted, actionable
    # suggestion for locator, table, navigation, assertion and data failures.
    diagnostics = _public_failure_diagnostics(safe_failure)
    known_runner_signal = bool(
        diagnostics
        or re.search(
            r"(?:ReferenceError|TypeError|SyntaxError):|Expected page, dialog, drawer|"
            r"Runner structured failure|AGENT_RUNNER_DIAGNOSTIC",
            safe_failure,
            flags=re.IGNORECASE,
        )
    )
    if known_runner_signal:
        formatted = _public_platform_failure_message(safe_failure, healer_skip_reason)
        extracted = _extract_failure_solution(formatted)
        if extracted:
            return extracted

    if any(
        marker in category or marker in corpus
        for marker in (
            "case_definition_conflict",
            "case_definition_validation",
            "semantic_contract_gaps",
            "用例业务动作覆盖校验失败",
            "用例定义冲突",
        )
    ):
        return (
            "细化用例描述，明确目标页面、业务对象和最终要验证的结果；将每个操作写成独立、可观察的步骤，"
            "为每一步补充精确预期。描述与步骤/预期冲突时，以步骤和预期为准；没有冲突时再结合描述探索，"
            "修订后重新运行。"
        )

    if any(
        marker in category or marker in corpus
        for marker in (
            "test_data_required",
            "business_context_missing",
            "existing.business.value",
            "已有业务值",
            "测试数据",
            "真实业务值",
        )
    ):
        return (
            "补充目标页面中真实存在的业务数据，并写明字段名、匹配条件和数据来源；不要使用猜测值、固定行号、"
            "空字符串或未证明的环境变量。若业务要求测试空值，请在步骤中明确写明“留空/清空/输入空值”。"
        )

    if any(
        marker in category or marker in corpus
        for marker in (
            "auth",
            "captcha",
            "mfa",
            "otp",
            "password",
            "登录",
            "会话",
            "未认证",
            "unauthenticated",
        )
    ):
        return (
            "检查当前运行环境的 TEST_USERNAME、TEST_PASSWORD、TEST_CAPTCHA（以及需要的 OTP/MFA）是否已配置且有效，"
            "确认账号有目标门户和业务数据权限，并重新建立登录会话；不要把登录页/门户选择问题当成业务控件不存在。"
        )

    if any(
        marker in category or marker in corpus
        for marker in (
            "target_environment_http_error",
            "platform_readiness",
            "502",
            "503",
            "504",
            "目标站点访问失败",
            "connection refused",
            "network",
        )
    ):
        return (
            "检查目标环境是否在线、目标 URL/项目/环境选择是否正确，以及 Agent 到目标站点的网络连通性；"
            "先恢复环境或等待服务稳定，再重新运行，不要通过修改用例断言掩盖环境故障。"
        )

    if any(
        marker in category or marker in corpus
        for marker in (
            "provider",
            "llm_provider",
            "quota",
            "api key",
            "model does not exist",
            "unsupported llm",
            "模型",
            "配额",
            "密钥",
        )
    ):
        return (
            "检查 LLM_PROVIDER、LLM_MODEL、API Key/配额及 provider 配置是否可用；优先切换到已配置且有配额的同阶段模型，"
            "恢复后从当前失败阶段重试，不要重新猜测页面操作。"
        )

    if "unbounded local typescript rewrite" in corpus:
        return "查看失败步骤和当前证据，改为受限的 DSL/helper 修复；确认候选代码通过结构、业务覆盖和 Runner 验证后再发布。"

    if any(
        marker in category or marker in corpus
        for marker in (
            "detail_presentation_mismatch",
            "postcondition_oracle_gap",
            "postcondition_failed",
            "预期结果未出现",
        )
    ):
        return (
            "使用详情页标题、详情正文或已观察的详情 URL 作为断言；不要把“查看详情/查看/详情”按钮文案当作详情内容，"
            "并确认断言发生在实际活动的详情页面。"
        )

    if any(marker in category or marker in corpus for marker in ("locator", "table_column", "table_row", "click_")):
        return (
            "核对用例中的页面、父菜单、表格字段、行匹配条件和按钮名称是否与当前页面一致；补充精确的角色/父级/文本范围，"
            "确认页面加载、权限和分页状态后再运行。"
        )

    if any(marker in category or marker in corpus for marker in ("generator", "action_dsl", "typescript", "syntaxerror", "生成")):
        return (
            "精确化每个操作步骤及其可观察预期，检查 Action DSL 是否覆盖全部业务动作、字段和断言；"
            "确认生成的 Playwright TS 引用的 helper 已包含在平台自包含源码中，再重新生成并运行。"
        )

    if any(marker in category or marker in corpus for marker in ("architect", "拆分", "suite_contract")):
        return (
            "补充清晰的业务目标、前置条件、操作步骤和预期结果，确保每个拆分用例都能独立执行并有明确验收标准；"
            "修订后重新进行 Architect 拆分。"
        )

    if any(marker in category or marker in corpus for marker in ("planner", "page_discovery", "mcp", "browser", "导航", "页面探索")):
        return (
            "确认初始 URL、登录前置条件和目标门户正确，检查浏览器/MCP 会话与页面是否可访问；"
            "同时细化描述、步骤和预期，让 Planner 能判断每一步的完成标志，再从 Planner 阶段重试。"
        )

    if any(marker in category or marker in corpus for marker in ("runner", "healer", "playwright", "runner_failure")):
        return (
            "查看 Runner 失败步骤、页面截图、快照和 Trace，判断是环境/权限问题还是用例控件或预期不准确；"
            "修订后重新执行完整 Runner，只有验证通过的 Playwright TS 才会发布。"
        )

    if any(marker in category or marker in corpus for marker in ("api", "karate", "openapi", "接口")):
        return (
            "核对 API 文档、请求方法、URL、认证信息、请求参数和预期响应；补充可复现的接口样例与断言后，重新执行 API Planner/Generator/Runner。"
        )

    if any(marker in category or marker in corpus for marker in ("cancel", "停止", "取消")):
        return "确认任务是否被主动停止；如果不是预期操作，请重新启动该用例，并等待 Runner 完成验证。"

    return (
        "查看失败阶段对应的错误摘要、截图、页面快照和 Trace，先确认目标环境/登录状态，再细化描述、操作步骤和预期；"
        "修订后重新运行，系统不会发布未通过 Runner 验证的代码。"
    )


def _failure_message_with_solution(
    message: str,
    *,
    raw_failure: str = "",
    failed_stage: str = "",
    failure_category: str = "",
    terminal_status: str = "",
    triage_category: str = "",
    healer_skip_reason: str = "",
    semantic_contract_gaps: list[Any] | None = None,
) -> str:
    safe_message = _public_failure_text(message, limit=1600)
    if not safe_message:
        return safe_message
    if _extract_failure_solution(safe_message):
        return safe_message
    advice = _failure_solution_for_context(
        raw_failure=raw_failure,
        failed_stage=failed_stage,
        failure_category=failure_category,
        terminal_status=terminal_status,
        triage_category=triage_category,
        healer_skip_reason=healer_skip_reason,
        semantic_contract_gaps=semantic_contract_gaps,
    )
    return f"{safe_message}\n解决建议：{advice}"


def format_agent_failure_message(
    raw_failure: Any,
    *,
    failed_stage: str = "",
    failure_category: str = "",
    triage_category: str = "",
    terminal_status: str = "",
    healer_skip_reason: str = "",
    semantic_contract_gaps: list[Any] | None = None,
) -> str:
    """Return a tester-facing Agent error with a safe remediation appended.

    This is the small public adapter used by the Streamlit UI and other local
    callers.  Job APIs use the richer mapping sanitizer above, while direct
    stage calls can use this function without knowing the private result
    pipeline.
    """

    safe_failure = _failure_context_value(raw_failure, limit=1600)
    if not safe_failure:
        return ""
    stage = str(failed_stage or "")
    if stage.casefold() in {"runner", "platform_runner", "runner_failure"} or _public_failure_diagnostics(safe_failure):
        formatted = _public_platform_failure_message(safe_failure, healer_skip_reason)
        if formatted:
            return formatted
    return _failure_message_with_solution(
        safe_failure,
        raw_failure=safe_failure,
        failed_stage=stage,
        failure_category=failure_category,
        terminal_status=terminal_status,
        triage_category=triage_category,
        healer_skip_reason=healer_skip_reason,
        semantic_contract_gaps=semantic_contract_gaps,
    )


def _append_public_failure_solutions(
    payload: dict[str, Any],
    *,
    default_stage: str = "",
) -> dict[str, Any]:
    """Append safe, context-specific advice to every public failed mapping."""

    result = dict(payload)
    for field in ("items", "cases"):
        values = result.get(field)
        if isinstance(values, list):
            result[field] = [
                _append_public_failure_solutions(value, default_stage=default_stage)
                if isinstance(value, dict)
                else value
                for value in values
            ]

    status = str(result.get("terminal_status") or result.get("status") or "").upper()
    failed = (
        result.get("success") is False
        or result.get("final_success") is False
        or status in {"INTERNAL_AUTOMATION_FAILURE", "AUTOMATION_RECOVERY_PENDING", "HUMAN_BLOCKED", "SUT_DEFECT"}
    )
    if not failed or status == "PASSED":
        return result

    context = _failure_context_from_mapping(result, default_stage=default_stage)
    for field in (
        "summary",
        "failure_reason",
        "error",
        "runner_summary",
        "pipeline_runner_summary",
        "pipeline_failure_context",
        "blocked_reason",
    ):
        value = result.get(field)
        if value in (None, "", [], {}):
            continue
        result[field] = _failure_message_with_solution(
            str(value),
            raw_failure=str(context.get("raw_failure") or ""),
            failed_stage=str(context.get("failed_stage") or default_stage),
            failure_category=str(context.get("failure_category") or ""),
            terminal_status=str(context.get("terminal_status") or status),
            triage_category=str(context.get("triage_category") or ""),
            healer_skip_reason=str(context.get("healer_skip_reason") or ""),
            semantic_contract_gaps=list(context.get("semantic_contract_gaps") or []),
        )

    for field in ("healing_outcome", "public_outcome"):
        nested = result.get(field)
        if not isinstance(nested, dict):
            continue
        nested_result = dict(nested)
        nested_status = str(nested_result.get("status") or status).upper()
        if nested_status != "PASSED" and nested_result.get("summary"):
            nested_result["summary"] = _failure_message_with_solution(
                str(nested_result["summary"]),
                raw_failure=str(context.get("raw_failure") or ""),
                failed_stage=str(context.get("failed_stage") or default_stage),
                failure_category=str(context.get("failure_category") or ""),
                terminal_status=nested_status,
                triage_category=str(context.get("triage_category") or ""),
                healer_skip_reason=str(context.get("healer_skip_reason") or ""),
                semantic_contract_gaps=list(context.get("semantic_contract_gaps") or []),
            )
        result[field] = nested_result
    return result


def _public_sut_defect_message(healing_outcome: dict[str, Any], raw_failure: str = "") -> str:
    expected_values = healing_outcome.get("expected")
    if isinstance(expected_values, list):
        expected = "；".join(_public_failure_text(item, limit=180) for item in expected_values if _public_failure_text(item))
    else:
        expected = _public_failure_text(expected_values, limit=240)
    actual = _public_failure_text(healing_outcome.get("actual"), limit=320)
    if expected or actual:
        return (
            f"失败原因：网站实际结果与用例预期不一致。预期：{expected or '未记录'}；实际：{actual or '未记录'}。 "
            "建议检查：先确认请求和业务对象确实已更新；若实际值仍稳定不符合预期，检查网站功能/接口返回；若预期文本或字段本身写错，核对并修正用例描述。"
        )
    return _public_platform_failure_message(raw_failure)


def _context_data_flow_from_dsl(action_dsl: str) -> dict[str, Any]:
    try:
        return dict(action_plan_metadata(parse_action_plan_json(action_dsl)).get("context_data_flow") or {})
    except (TypeError, ValueError):
        return {"producers": [], "consumers": []}


def _ensure_full_agent_healing_outcome(result: dict[str, Any]) -> None:
    existing = result.get("healing_outcome")
    existing_status = str(result.get("terminal_status") or "")
    if isinstance(existing, dict) and existing_status in {
        "PASSED",
        "SUT_DEFECT",
        "HUMAN_BLOCKED",
        "INTERNAL_AUTOMATION_FAILURE",
    }:
        return

    items = [item for item in list(result.get("items") or []) if isinstance(item, dict)]
    outcomes = [
        dict(item.get("healing_outcome") or {})
        for item in items
        if isinstance(item.get("healing_outcome"), dict) and item.get("healing_outcome")
    ]
    selected: dict[str, Any] = {}
    for status in ("HUMAN_BLOCKED", "SUT_DEFECT", "INTERNAL_AUTOMATION_FAILURE"):
        selected = next((value for value in outcomes if value.get("status") == status), {})
        if selected:
            break
    if not selected and bool(result.get("success")):
        passed_outcomes = [value for value in outcomes if value.get("status") == "PASSED"]
        if len(passed_outcomes) == 1:
            selected = passed_outcomes[0]
        else:
            selected = HealingOutcome(
                status="PASSED",
                summary="全部执行项均经 Runner 验证通过。",
                evidence=[str(result.get("pipeline_runner_report_path") or "")],
            ).model_dump(mode="json", by_alias=True, exclude_none=True)
    elif not selected:
        selected = HealingOutcome(
            status="INTERNAL_AUTOMATION_FAILURE",
            summary=_INTERNAL_AUTOMATION_MESSAGE,
            maintenanceMessage=str(result.get("failure_reason") or result.get("summary") or ""),
        ).model_dump(mode="json", by_alias=True, exclude_none=True)

    result["terminal_status"] = str(selected.get("status") or "INTERNAL_AUTOMATION_FAILURE")
    result["healing_outcome"] = selected


def _planner_failure_reason(result: PlannerRunResult) -> str:
    return redact_sensitive_text(str(result.error or result.steps[-1] if result.steps else result.error or "").strip())


def _planner_failure_is_config_or_llm(result: PlannerRunResult) -> bool:
    text = _planner_failure_reason(result).lower()
    return any(
        marker in text
        for marker in (
            "unsupported llm_provider",
            "api key",
            "api quota",
            "model does not exist",
            "could not connect to openai",
            "could not connect to gemini",
            "permission",
            "unauthenticated",
            "rate limited",
        )
    )


def _planner_failure_is_setup_blocker(result: PlannerRunResult) -> bool:
    text = _planner_failure_reason(result).lower()
    return "planner setup" in text and any(
        marker in text
        for marker in (
            "could not replay",
            "could not verify url",
            "could not verify text",
            "could not verify any expected text",
            "blocked",
            "did not reach",
            "still looks like a login form",
            "required login fields",
            "checkpoint",
        )
    )


def _route_asset_id_for_setup_failure(route_asset_ids: list[str], reason: str) -> str:
    assets = expand_route_asset_chain(route_asset_ids)
    if not assets:
        return ""
    reason_lower = reason.lower()
    for asset in assets:
        if not asset.action_dsl.strip():
            continue
        try:
            plan = parse_action_plan_json(asset.action_dsl)
        except ValueError:
            continue
        for step in plan.steps:
            values = [
                str(getattr(step, "text", "") or ""),
                str(getattr(step, "label", "") or ""),
                str(getattr(step, "contains", "") or ""),
                str(getattr(step, "url", "") or ""),
            ]
            values.extend(str(item) for item in getattr(step, "texts", []) or [])
            if any(value and value.lower() in reason_lower for value in values):
                return asset.asset_id
    return assets[0].asset_id


def _planner_failure_is_transient_mcp(result: PlannerRunResult) -> bool:
    text = _planner_failure_reason(result).lower()
    if _planner_failure_is_config_or_llm(result) or _planner_failure_is_setup_blocker(result):
        return False
    return any(
        marker in text
        for marker in (
            "planner preflight tool",
            "planner setup tool",
            "planner tool",
            "timed out",
            "timeout",
            "stale element",
            "fresh snapshot",
            "mcp session disconnected",
            "browser context closed",
            "target page, context or browser has been closed",
            "econnreset",
            "broken pipe",
            "eof",
        )
    )


def _planner_recovery_used(result: PlannerRunResult | None) -> bool:
    return bool(
        result
        and (
            result.planner_recovery_used
            or any("Planner recovery" in step or "恢复计划" in step for step in result.steps)
        )
    )


def _planner_retry_summary(result: PlannerRunResult | None) -> str:
    if not result:
        return ""
    if result.plan_markdown:
        if result.steps:
            return result.steps[-1]
        return "Planner retry produced a plan."
    return _planner_failure_reason(result)


def _triage_category_zh(category: str) -> str:
    return {
        "passed": "已通过",
        "environment_or_dependency": "环境或依赖问题",
        "generated_spec_invalid": "生成代码结构错误",
        "modal_oracle_or_helper_gap": "弹窗断言或 helper 能力缺口",
        "detail_presentation_mismatch": "详情展示形态误判",
        "post_login_intermediate_state": "登录后门户/租户选择中间态",
        "generator_contract_gap": "Generator 合约缺口",
        "helper_gap": "共享 helper 能力缺口",
        "auth_environment_blocker": "账号/认证环境阻断",
        "auth_or_session": "认证/会话问题",
        "action_outcome_oracle_gap": "操作完成断言缺口",
        "dsl_capability_gap": "Action DSL 能力缺口",
        "planner_observation_gap": "Planner 观察缺口",
        "assertion_or_oracle_gap": "断言/验证点缺口",
        "timing_or_page_state": "时序或页面状态问题",
        "unknown": "未知问题",
    }.get(category, category or "未知问题")


def _triage_action_zh(action: str) -> str:
    return {
        "none": "无需处理",
        "fix_environment_then_rerun_runner": "修复环境或依赖后重跑 Runner",
        "rerun_generator_live_verification": "重跑 Generator 动态验证",
        "rerun_generator_preserving_immutable_manifest": "保留不可变业务意图并重跑 Generator",
        "rerun_generator_then_healer_with_modal_evidence": "依据弹窗证据重跑 Generator，失败后自动运行 Healer",
        "rerun_generator_with_shape_agnostic_detail_evidence_then_healer": "依据详情页或标签页证据重跑 Generator，重复失败后直接运行 Healer",
        "select_post_login_destination_then_continue": "先选择登录后的门户/租户/工作区，再继续业务断言",
        "rerender_with_captcha_inside_login_with_fields": "把验证码填充纳入登录 DSL 后重新生成",
        "extend_login_helper_then_rerun_runner": "扩展登录 helper 后重跑 Runner",
        "refresh_auth_state_then_rerun_planner_generator_runner": "刷新认证状态后重跑 Planner/Generator/Runner",
        "resolve_account_blocker_then_rerun_auto": "处理测试账号阻断状态后重跑 Auto",
        "rerun_generator_then_healer_with_action_evidence": "依据操作结果证据重跑 Generator，失败后自动运行 Healer",
        "extend_helper_or_add_dsl_capability": "扩展 helper 或新增 DSL 能力",
        "extend_action_dsl_and_renderer": "扩展 Action DSL 和渲染器",
        "rerun_planner_explorer_then_generator_live": "重跑 Planner Explorer 和 Generator 动态验证",
        "run_healer_once": "运行一次 Healer",
    }.get(action, action or "未知处理")


def _triage_owner_zh(owner: str) -> str:
    return {
        "runner": "Runner",
        "environment": "环境/依赖",
        "generator": "Generator",
        "generator_renderer": "Generator 渲染器",
        "codebase": "代码库能力",
        "auth_setup": "认证配置",
        "planner_generator": "Planner/Generator",
        "healer": "Healer",
    }.get(owner, owner or "未知")

class AgentService:
    """Service facade for staged Agent execution and background jobs."""

    def __init__(
        self,
        *,
        max_workers: int = 4,
        platform_mcp: PlatformGateway | None = None,
        recover_persisted_jobs: bool = False,
    ) -> None:
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="agent-service")
        self._cancel_events: dict[str, threading.Event] = {}
        self._cancel_reasons: dict[str, str] = {}
        self._cancel_events_lock = threading.Lock()
        self._futures: dict[str, Future[Any]] = {}
        self._platform_mcp = platform_mcp
        self._platform_batch_parents: dict[str, tuple[str, int, int]] = {}
        self.recovered_job_ids = (
            recover_interrupted_jobs() if recover_persisted_jobs else []
        )


    def _register_cancel_event(
        self,
        job_id: str,
        shared_event: threading.Event | None = None,
    ) -> threading.Event:
        with self._cancel_events_lock:
            current = self._cancel_events.get(job_id)
            if current is not None:
                return current
            current = shared_event or threading.Event()
            self._cancel_events[job_id] = current
            return current

    def _cancel_event_for(self, job_id: str) -> threading.Event | None:
        if not job_id:
            return None
        with self._cancel_events_lock:
            return self._cancel_events.get(job_id)

    def _cancel_requested(self, job_id: str) -> bool:
        cancel_event = self._cancel_event_for(job_id)
        if cancel_event and cancel_event.is_set():
            return True
        state = load_job_state(job_id) if job_id else None
        result = state.result if state and isinstance(state.result, dict) else {}
        return bool(result.get("cancelled") is True)

    def _cancellation_reason(self, job_id: str, default: str = "任务已由用户停止。") -> str:
        with self._cancel_events_lock:
            remembered = self._cancel_reasons.get(job_id, "")
        if remembered:
            return remembered
        state = load_job_state(job_id) if job_id else None
        result = state.result if state and isinstance(state.result, dict) else {}
        return str(result.get("cancellation_reason") or result.get("failure_reason") or default)
    def _raise_if_cancelled(self, job_id: str) -> None:
        if job_id and self._cancel_requested(job_id):
            raise JobCancelledError("Agent job cancellation requested.")

    def _mark_job_cancelled(self, job_id: str, *, reason: str) -> JobState:
        state = load_job_state(job_id)
        if not state:
            raise ValueError(f"Job not found: {job_id}")
        existing_result = state.result if isinstance(state.result, dict) else {}
        if state.status in {"completed", "failed"} and existing_result.get("cancelled") is not True:
            return state
        if existing_result.get("cancelled") is True:
            return state
        result = {
            **existing_result,
            "success": False,
            "cancelled": True,
            "cancellation_reason": reason,
            "failed_stage": state.current_stage or state.kind,
            "failure_reason": reason,
            "summary": reason,
        }
        return save_job_state(
            state.model_copy(
                update={
                    "status": "failed",
                    "progress": 1.0,
                    "error": reason,
                    "result": result,
                    "events": [*state.events, event("cancelled", reason, level="warning")],
                    "completed_at": now_iso(),
                }
            )
        )

    def cancel_job(
        self,
        job_id: str,
        *,
        requesting_client_id: str = "",
        reason: str = "任务已由用户停止。",
    ) -> JobState:
        state = load_job_state(job_id)
        if not state:
            raise ValueError(f"Job not found: {job_id}")
        self._authorize_job_owner(state, requesting_client_id)
        if state.status in {"completed", "failed"}:
            return state

        related_job_ids: set[str] = set()
        pending = [job_id]
        while pending:
            current_job_id = pending.pop()
            if not current_job_id or current_job_id in related_job_ids:
                continue
            related_job_ids.add(current_job_id)
            current_state = load_job_state(current_job_id)
            refs = current_state.artifact_refs if current_state and isinstance(current_state.artifact_refs, dict) else {}
            parent_id = str(refs.get("platform_batch_parent_job_id") or "").strip()
            if parent_id and parent_id not in related_job_ids:
                pending.append(parent_id)
            current_child_id = str(refs.get("platform_current_child_job_id") or "").strip()
            if current_child_id and current_child_id not in related_job_ids:
                pending.append(current_child_id)
            for child_id in refs.get("platform_batch_child_job_ids") or []:
                child_text = str(child_id or "").strip()
                if child_text and child_text not in related_job_ids:
                    pending.append(child_text)
            parent_link = self._platform_batch_parents.get(current_job_id)
            if parent_link and parent_link[0] not in related_job_ids:
                pending.append(parent_link[0])
            for child_id, link in list(self._platform_batch_parents.items()):
                if link[0] == current_job_id and child_id not in related_job_ids:
                    pending.append(child_id)

        shared_event = self._cancel_event_for(job_id) or self._register_cancel_event(job_id)
        shared_event.set()
        ordered_job_ids = [job_id, *sorted(related_job_ids - {job_id})]
        with self._cancel_events_lock:
            for related_job_id in ordered_job_ids:
                self._cancel_reasons[related_job_id] = reason
        for related_job_id in ordered_job_ids:
            self._register_cancel_event(related_job_id, shared_event).set()
            future = self._futures.get(related_job_id)
            if future is not None:
                future.cancel()
            related_state = load_job_state(related_job_id)
            if related_state and related_state.status not in {"completed", "failed"}:
                self._mark_job_cancelled(related_job_id, reason=reason)
        return load_job_state(job_id) or state
    def _platform_gateway(self) -> PlatformGateway:
        if self._platform_mcp is None:
            self._platform_mcp = PlatformMCPGateway()
        return self._platform_mcp

    def _case_id_for_request(
        self,
        *,
        instruction: str,
        initial_url: str | None,
        case_id: str = "",
        platform_project_id: str = "",
        platform_suite_id: str = "",
        platform_case_id: str = "",
    ) -> str:
        return resolve_case_id(
            initial_url=initial_url,
            instruction=instruction,
            case_id=case_id,
            platform_project_id=platform_project_id,
            platform_suite_id=platform_suite_id,
            platform_case_id=platform_case_id,
        )

    def _ensure_case_state(
        self,
        *,
        case_id: str,
        instruction: str = "",
        initial_url: str | None = None,
        llm_provider: str | None = None,
        llm_model: str | None = None,
        platform_project_id: str = "",
        platform_suite_id: str = "",
        platform_scenario_id: str = "",
        platform_case_id: str = "",
        platform_writeback_case_id: str = "",
        platform_writeback_enabled: bool = False,
    ) -> CaseState:
        existing = load_case_state(case_id)
        if existing:
            updates: dict[str, Any] = {}
            # Migrate state written by the removed Agent-owned asset system;
            # platform generation_context is now the only prerequisite source.
            if existing.route_asset_ids:
                updates["route_asset_ids"] = []
            # Once a Manifest is frozen, the stored requirement is the
            # authoritative business intent.  Planner/Generator commonly pass
            # an execution-only authentication wrapper here; allowing it to
            # overwrite the requirement makes every subsequent Runner request
            # fail the frozen requirement hash and can trigger endless recovery.
            if (
                instruction
                and existing.requirement != instruction
                and existing.immutable_manifest is None
            ):
                updates["requirement"] = instruction
            if initial_url is not None and existing.initial_url != initial_url:
                updates["initial_url"] = initial_url
            if llm_provider and not existing.llm_provider:
                updates["llm_provider"] = llm_provider
            if llm_model and not existing.llm_model:
                updates["llm_model"] = llm_model
            if platform_project_id and not existing.platform_project_id:
                updates["platform_project_id"] = platform_project_id
            if platform_suite_id and not existing.platform_suite_id:
                updates["platform_suite_id"] = platform_suite_id
            if platform_scenario_id and not existing.platform_scenario_id:
                updates["platform_scenario_id"] = platform_scenario_id
            if platform_case_id and not existing.platform_case_id:
                updates["platform_case_id"] = platform_case_id
            if platform_writeback_case_id and not existing.platform_writeback_case_id:
                updates["platform_writeback_case_id"] = platform_writeback_case_id
            if platform_writeback_enabled and not existing.platform_writeback_enabled:
                updates["platform_writeback_enabled"] = True
            if updates:
                existing = save_case_state(existing.model_copy(update=updates))
            return existing

        return save_case_state(
            CaseState(
                case_id=case_id,
                platform_project_id=platform_project_id,
                platform_suite_id=platform_suite_id,
                platform_scenario_id=platform_scenario_id,
                platform_case_id=platform_case_id,
                platform_writeback_case_id=platform_writeback_case_id,
                platform_writeback_enabled=platform_writeback_enabled,
                requirement=instruction,
                initial_url=initial_url,
                llm_provider=llm_provider or "",
                llm_model=llm_model or "",
                events=[event("service", "Case state created.")],
            )
        )

    def _append_platform_event(
        self,
        state: CaseState,
        *,
        message: str,
        level: str = "info",
        job_id: str = "",
        artifact_refs: dict[str, Any] | None = None,
    ) -> CaseState:
        updated = save_case_state(
            state.model_copy(
                update={
                    "events": [
                        *state.events,
                        event("platform_writeback", message, level=level),
                    ]
                }
            )
        )
        if job_id:
            self._update_job(
                job_id,
                message=message,
                level=level,
                artifact_refs=artifact_refs,
            )
        return updated

    def _ensure_platform_case_for_generator(
        self,
        state: CaseState,
        request: GeneratorRequest,
        *,
        job_id: str = "",
    ) -> CaseState:
        if not request.platform_writeback_enabled:
            return state
        if state.platform_writeback_case_id:
            return state
        scenario_id = (request.platform_scenario_id or state.platform_scenario_id).strip()
        if not scenario_id:
            return self._append_platform_event(
                state,
                message="Platform writeback skipped because no platform scenario or existing case was selected.",
                level="warning",
                job_id=job_id,
            )

        instruction = (request.instruction or state.requirement).strip()
        first_line = next((line.strip() for line in instruction.splitlines() if line.strip()), "")
        case_name = first_line[:160] or f"Agent UI case {state.case_id}"
        try:
            created = _run_async(
                self._platform_gateway().create_ui_case(
                    scenario_id=scenario_id,
                    name=case_name,
                    description=instruction,
                )
            )
            case = created.get("case")
            platform_case_id = str(case.get("id") if isinstance(case, dict) else "").strip()
            if not platform_case_id:
                raise RuntimeError("Platform MCP create_ui_case returned no case ID.")
        except Exception as exc:
            return self._append_platform_event(
                state,
                message=f"Platform UI case creation failed; local generation will continue: {type(exc).__name__}: {exc}",
                level="warning",
                job_id=job_id,
                artifact_refs={"platform_writeback_error": str(exc)},
            )

        state = self._update_case(
            state,
            stage="platform_case_created",
            message="Platform UI case shell created.",
            platform_scenario_id=scenario_id,
            platform_writeback_case_id=platform_case_id,
            platform_writeback_enabled=True,
        )
        if job_id:
            self._update_job(
                job_id,
                message="Platform UI case shell created.",
                artifact_refs={"platform_writeback_case_id": platform_case_id},
            )
        return state

    def _save_platform_case_source(
        self,
        state: CaseState,
        *,
        source: str,
        change_summary: str,
        enabled: bool,
        job_id: str = "",
    ) -> CaseState:
        if not enabled or not state.platform_writeback_case_id or not source.strip():
            return state
        try:
            platform_source = to_platform_playwright_source(source)
            _run_async(
                self._platform_gateway().save_ui_case_source(
                    case_id=state.platform_writeback_case_id,
                    source=platform_source,
                    change_summary=change_summary,
                )
            )
        except Exception as exc:
            return self._append_platform_event(
                state,
                message=f"Platform source save failed; the local result remains available: {type(exc).__name__}: {exc}",
                level="warning",
                job_id=job_id,
                artifact_refs={"platform_writeback_error": str(exc)},
            )
        return self._append_platform_event(
            state,
            message="Generated source saved to the platform case.",
            job_id=job_id,
            artifact_refs={"platform_writeback_case_id": state.platform_writeback_case_id},
        )

    def _resolve_platform_target_for_full_run(
        self,
        request: FullAgentRunRequest,
    ) -> tuple[FullAgentRunRequest, PlatformTarget | None]:
        if not request.platform_writeback_enabled:
            return request, None
        if request.platform_writeback_case_id.strip() or request.platform_scenario_id.strip():
            return request, None
        if not request.platform_auto_resolve:
            return request, None

        target = _run_async(
            resolve_platform_target(
                gateway=self._platform_gateway(),
                instruction=request.instruction,
                initial_url=request.initial_url,
                llm_provider=request.llm_provider,
                llm_model=request.llm_model,
            )
        )
        return (
            request.model_copy(
                update={
                    "platform_project_id": target.project_id,
                    "platform_scenario_id": target.scenario_id,
                }
            ),
            target,
        )

    def _route_asset_ids_for_suite_item(self, *, suite_id: str = "", item_id: str = "") -> list[str]:
        if not suite_id or not item_id:
            return []
        suite = load_suite_by_id(suite_id)
        if not suite:
            return []
        draft_asset_ids = route_asset_ids_for_draft(suite, item_id)
        if draft_asset_ids:
            return draft_asset_ids
        return route_asset_ids_for_route(suite, item_id)

    def _suite_item_state_updates(self, *, suite_id: str = "", item_id: str = "") -> dict[str, str]:
        if not suite_id or not item_id:
            return {}
        suite = load_suite_by_id(suite_id)
        if not suite:
            return {}
        if any(draft.draft_id == item_id for draft in suite.drafts):
            return {"suite_id": suite_id, "draft_id": item_id, "route_id": ""}
        if any(route.route_id == item_id for route in suite.route_fragments):
            return {"suite_id": suite_id, "route_id": item_id, "draft_id": ""}
        return {"suite_id": suite_id}

    def _request_suite_item_refs(self, *, suite_id: str = "", suite_item_id: str = "", platform_suite_id: str = "", platform_case_id: str = "") -> tuple[str, str]:
        resolved_suite_id = suite_id or (platform_suite_id if platform_suite_id.startswith("suite_") else "")
        resolved_item_id = suite_item_id or platform_case_id
        return resolved_suite_id, resolved_item_id

    def _route_asset_generated_code(
        self,
        route_asset_ids: list[str],
        *,
        instruction: str = "",
        initial_url: str | None = None,
    ) -> tuple[str, list[str]]:
        warnings: list[str] = []
        if not route_asset_ids:
            return "", warnings
        action_dsl = compose_asset_action_dsl(route_asset_ids)
        generated_code = ""
        if action_dsl.strip():
            try:
                generated_code = render_asset_generated_code(
                    route_asset_ids,
                    instruction=instruction or "reused route asset flow",
                    initial_url=initial_url,
                )
            except Exception as exc:
                warnings.append(f"Could not render generated code from route assets: {type(exc).__name__}: {exc}")
        if not generated_code:
            assets = expand_route_asset_chain(route_asset_ids)
            if assets:
                fallback_code = assets[-1].generated_code.strip()
                if self._route_asset_code_needs_refresh(fallback_code):
                    warnings.append(
                        "Stored route asset generated code contains an obsolete checkpoint-skip guard; regenerate it before Runner."
                    )
                else:
                    generated_code = fallback_code
        return generated_code, warnings

    def _route_asset_code_needs_refresh(self, generated_code: str) -> bool:
        return "routeAssetCheckpointReady" in generated_code

    def _route_asset_live_validation_enabled(self, request: FullAgentRunRequest) -> bool:
        return bool(request.validate_route_assets_before_reuse and request.browser_headless is not None)

    async def _validate_route_asset_chain_live_async(
        self,
        *,
        route_asset_ids: list[str],
        initial_url: str | None,
        browser_headless: bool | None,
        job_id: str,
    ) -> dict[str, Any]:
        if not route_asset_ids:
            return {"valid": True, "validated_asset_ids": [], "failed_asset_id": "", "reason": "", "steps": []}
        steps: list[str] = []
        validated_asset_ids: list[str] = []
        async with playwright_mcp_session(headless=browser_headless) as mcp:
            preflight = await run_browser_preflight(
                mcp=mcp,
                initial_url=initial_url,
                stage_name="RouteAssetValidation",
            )
            steps.extend(preflight.steps)
            for asset, segment_dsl in _asset_chain_incremental_dsls(route_asset_ids):
                if not segment_dsl.strip():
                    reason = f"Route asset {asset.asset_id} has no replayable Action DSL segment."
                    mark_route_asset_validation_failed(asset.asset_id, reason=reason, job_id=job_id)
                    steps.append(reason)
                    return {
                        "valid": False,
                        "validated_asset_ids": validated_asset_ids,
                        "failed_asset_id": asset.asset_id,
                        "reason": reason,
                        "steps": steps,
                    }
                result = await execute_planner_setup_action_dsl(mcp, segment_dsl)
                steps.extend(result.steps)
                if result.setup_blocked or result.warning:
                    reason = result.warning or f"Route asset {asset.asset_id} did not reach its checkpoint."
                    mark_route_asset_validation_failed(asset.asset_id, reason=reason, job_id=job_id)
                    steps.append(f"Route asset validation failed for {asset.asset_id}: {reason}")
                    return {
                        "valid": False,
                        "validated_asset_ids": validated_asset_ids,
                        "failed_asset_id": asset.asset_id,
                        "reason": reason,
                        "steps": steps,
                    }
                mark_route_asset_validation_passed(asset.asset_id)
                validated_asset_ids.append(asset.asset_id)
                steps.append(f"Route asset validation passed for {asset.asset_id}.")
        return {
            "valid": True,
            "validated_asset_ids": [asset.asset_id for asset in expand_route_asset_chain(route_asset_ids)],
            "failed_asset_id": "",
            "reason": "",
            "steps": steps,
        }

    def _validate_route_asset_chain_live(
        self,
        *,
        route_asset_ids: list[str],
        initial_url: str | None,
        browser_headless: bool | None,
        job_id: str,
    ) -> dict[str, Any]:
        try:
            return _run_async(
                self._validate_route_asset_chain_live_async(
                    route_asset_ids=route_asset_ids,
                    initial_url=initial_url,
                    browser_headless=browser_headless,
                    job_id=job_id,
                )
            )
        except Exception as exc:
            reason = f"Route asset validation could not run: {type(exc).__name__}: {exc}"
            return {"valid": False, "validated_asset_ids": [], "failed_asset_id": "", "reason": reason, "steps": [reason]}

    def _update_case(
        self,
        state: CaseState,
        *,
        stage: str,
        message: str,
        harness_event_data: dict[str, Any] | None = None,
        **updates: Any,
    ) -> CaseState:
        # Callers may retain a CaseState while nested Runner/Healer calls append
        # audit events. Always merge onto the latest stored state so a later
        # update cannot erase those events with a stale in-memory copy.
        current = load_case_state(state.case_id) or state
        events = [*current.events, event(stage, message)]
        timeline = list(current.harness_timeline)
        if harness_event_data:
            timeline.append(
                harness_event(
                    stage=stage,
                    case_id=state.case_id,
                    **harness_event_data,
                )
            )
        return save_case_state(
            current.model_copy(
                update={
                    **updates,
                    "current_stage": stage,
                    "events": events,
                    "harness_timeline": timeline,
                }
            )
        )

    def _update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        stage: str | None = None,
        progress: float | None = None,
        message: str | None = None,
        level: str = "info",
        result: BaseModel | dict[str, Any] | None = None,
        error: str | None = None,
        run_id: str = "",
        case_id: str = "",
        suite_id: str = "",
        artifact_refs: dict[str, Any] | None = None,
        harness_event_data: dict[str, Any] | None = None,
    ) -> JobState:
        job = load_job_state(job_id)
        if not job:
            raise ValueError(f"Unknown job_id: {job_id}")
        if self._cancel_requested(job_id):
            raise JobCancelledError("Agent job cancellation requested.")
        updates: dict[str, Any] = {}
        if status:
            updates["status"] = status
        if stage is not None:
            updates["current_stage"] = stage
        if progress is not None:
            updates["progress"] = max(0.0, min(1.0, float(progress)))
        if result is not None:
            updates["result"] = _model_to_dict(result)
        if error is not None:
            updates["error"] = error
        if run_id:
            updates["run_id"] = run_id
        if case_id:
            updates["case_id"] = case_id
        if suite_id:
            updates["suite_id"] = suite_id
        if artifact_refs:
            updates["artifact_refs"] = _merge_artifact_refs(job.artifact_refs, artifact_refs)
        if status == "running" and not job.started_at:
            updates["started_at"] = now_iso()
        if status in {"completed", "failed"}:
            updates["completed_at"] = now_iso()
        events = list(job.events)
        if message:
            events.append(event(stage or job.current_stage or job.kind, message, level=level))
            updates["events"] = events
        if harness_event_data:
            updates["harness_timeline"] = [
                *job.harness_timeline,
                harness_event(
                    stage=stage or job.current_stage or job.kind,
                    run_id=run_id or job.run_id or job_id,
                    case_id=case_id or job.case_id,
                    artifact_references=artifact_refs or {},
                    **harness_event_data,
                ),
            ]
        saved = save_job_state(job.model_copy(update=updates))
        self._mirror_platform_batch_progress(saved)
        return saved

    def _mirror_platform_batch_progress(self, child: JobState) -> None:
        """Expose a synchronous platform child's live stage on its batch job."""
        link = self._platform_batch_parents.get(child.job_id)
        if not link:
            return
        parent_job_id, index, total = link
        parent = load_job_state(parent_job_id)
        if not parent or parent.status in {"completed", "failed"}:
            return
        child_progress = max(0.0, min(1.0, float(child.progress or 0.0)))
        mirrored_progress = ((index - 1) + child_progress) / max(1, total)
        child_stage = child.current_stage or child.kind
        mirrored_stage = f"platform_batch:{child_stage}"
        updates: dict[str, Any] = {
            "current_stage": mirrored_stage,
            "progress": max(float(parent.progress or 0.0), min(0.99, mirrored_progress)),
        }
        runtime_refs = {
            key: value
            for key, value in child.artifact_refs.items()
            if key.startswith("platform_runtime_")
        }
        if runtime_refs:
            updates["artifact_refs"] = _merge_artifact_refs(
                parent.artifact_refs,
                {
                    "platform_current_child_job_id": child.job_id,
                    "platform_current_case_id": child.artifact_refs.get(
                        "platform_case_id",
                        "",
                    ),
                    **runtime_refs,
                },
            )
        if mirrored_stage != parent.current_stage:
            updates["events"] = [
                *parent.events,
                event(
                    mirrored_stage,
                    f"Platform Auto case {index}/{total} entered {child_stage}.",
                ),
            ]
        save_job_state(parent.model_copy(update=updates))

    def _stage_progress(self, job_id: str, fallback: float) -> float:
        job = load_job_state(job_id) if job_id else None
        if job and job.kind == "full_agent":
            return max(float(job.progress or 0.0), fallback)
        return fallback

    def _start_job(
        self,
        *,
        kind: str,
        work: Callable[[str], BaseModel | dict[str, Any] | None],
        case_id: str = "",
        suite_id: str = "",
        owner_client_id: str = "",
    ) -> JobStartResponse:
        owner_client_id = owner_client_id.strip()
        job = save_job_state(
            JobState(
                job_id=new_job_id(kind),
                kind=kind,
                status="queued",
                current_stage=kind,
                case_id=case_id,
                suite_id=suite_id,
                artifact_refs={"mcp_client_id": owner_client_id} if owner_client_id else {},
                events=[event(kind, "Job queued.")],
            )
        )
        self._register_cancel_event(job.job_id)


        def runner() -> BaseModel | dict[str, Any] | None:
            self._update_job(job.job_id, status="running", progress=0.01, message="Job started.")
            try:
                # Planner and browser setup still consume process environment
                # variables. Serialize all jobs so a platform credential scope
                # cannot overlap a staged/local job in another worker.
                with runtime_execution_guard():
                    self._raise_if_cancelled(job.job_id)
                    result = work(job.job_id)
                    self._raise_if_cancelled(job.job_id)
                result_payload = _model_to_dict(result) if result is not None else {}
                requested_job_status = ""
                if isinstance(result_payload, dict):
                    requested_job_status = str(result_payload.get("job_status") or "")
                if requested_job_status == "waiting_approval":
                    self._update_job(
                        job.job_id,
                        status="waiting_approval",
                        stage=str(result_payload.get("current_stage") or "architect_review"),
                        progress=float(result_payload.get("progress") or 0.28),
                        message=str(result_payload.get("message") or "等待人工确认 Architect 拆分结果。"),
                        result=result,
                        case_id=str(result_payload.get("case_id") or ""),
                        suite_id=str(result_payload.get("suite_id") or ""),
                        artifact_refs={
                            "suite_id": str(result_payload.get("suite_id") or ""),
                            "approval_required": bool(result_payload.get("approval_required", True)),
                            "approval_status": str(result_payload.get("approval_status") or "pending"),
                            "full_agent_request": result_payload.get("full_agent_request") or {},
                        },
                    )
                    return result
                completed_successfully = bool(
                    result_payload.get("success")
                    or result_payload.get("final_success")
                    or str(result_payload.get("terminal_status") or "").upper() == "PASSED"
                )
                self._update_job(
                    job.job_id,
                    status="completed",
                    progress=1.0,
                    message="Job completed.",
                    result=result,
                    error="" if completed_successfully else None,
                )
                return result
            except Exception as exc:
                if isinstance(exc, JobCancelledError) or self._cancel_requested(job.job_id):
                    reason = self._cancellation_reason(job.job_id)
                    cancelled = self._mark_job_cancelled(job.job_id, reason=reason)
                    return cancelled.result or {}
                self._update_job(
                    job.job_id,
                    status="failed",
                    progress=1.0,
                    message=f"Job failed: {type(exc).__name__}: {exc}",
                    level="error",
                    error=f"{type(exc).__name__}: {exc}",
                )
                raise

        self._futures[job.job_id] = self._executor.submit(runner)
        return JobStartResponse(job_id=job.job_id, status=job.status, case_id=case_id, suite_id=suite_id)

    def get_suite_state(self, suite_id: str) -> dict[str, Any]:
        suite = load_suite_by_id(suite_id)
        if not suite:
            raise ValueError(f"Suite not found: {suite_id}")
        return {
            "suite": suite.model_dump(),
            "summary": self._suite_review_summary(suite),
        }

    def _suite_review_summary(self, suite: TestSuiteDraft) -> dict[str, Any]:
        route_count = len(suite.route_fragments)
        draft_count = len(suite.drafts)
        approved_routes = sum(1 for route in suite.route_fragments if route.status in {"approved", "planned", "generated", "runner_passed", "verified"})
        approved_drafts = sum(1 for draft in suite.drafts if draft.status in {"approved", "planned", "generated", "runner_passed", "verified", "saved_verified", "route_covered"})
        runnable_drafts = sum(1 for draft in suite.drafts if draft.automatable and draft.risk_level != "blocked")
        return {
            "suite_id": suite.suite_id,
            "status": suite.status,
            "route_count": route_count,
            "draft_count": draft_count,
            "approved_routes": approved_routes,
            "approved_drafts": approved_drafts,
            "runnable_drafts": runnable_drafts,
            "requires_review": suite.status != "approved",
        }

    def _apply_route_patch(self, route: RouteFragment | None, patch: SuiteItemPatchRequest) -> RouteFragment:
        if route:
            payload = route.model_dump()
            original_payload = route.model_dump()
        else:
            if not (patch.title and patch.instruction):
                raise ValueError("New route requires title and instruction.")
            payload = {
                "route_id": patch.item_id,
                "title": patch.title,
                "instruction": patch.instruction,
                "depends_on_route": "",
                "depends_on_assets": [],
                "start": "",
                "end": "",
                "checkpoint": RouteCheckpoint().model_dump(),
                "status": "draft",
            }
            original_payload = None

        simple_fields = ["execution_order", "title", "instruction", "status", "depends_on_route", "depends_on_assets", "start", "end"]
        for field in simple_fields:
            value = getattr(patch, field)
            if value is not None:
                payload[field] = value
        checkpoint = dict(payload.get("checkpoint") or {})
        if patch.checkpoint_url_hint is not None:
            checkpoint["url_hint"] = patch.checkpoint_url_hint
        if patch.checkpoint_visible_texts is not None:
            checkpoint["visible_texts"] = patch.checkpoint_visible_texts
        if patch.checkpoint_notes is not None:
            checkpoint["notes"] = patch.checkpoint_notes
        payload["checkpoint"] = checkpoint

        semantic_fields = ("title", "instruction", "depends_on_route", "depends_on_assets", "start", "end", "checkpoint")
        semantic_changed = bool(original_payload) and any(payload.get(field) != original_payload.get(field) for field in semantic_fields)
        if semantic_changed:
            payload.update(
                {
                    "status": "draft",
                    "plan_markdown": "",
                    "action_dsl": "",
                    "generated_code": "",
                    "storage_state": "",
                    "runner_run_dir": "",
                    "last_error": "",
                }
            )
        return RouteFragment.model_validate(payload)

    def _apply_draft_patch(self, draft: TestCaseDraft | None, patch: SuiteItemPatchRequest) -> TestCaseDraft:
        if draft:
            payload = draft.model_dump()
            original_payload = draft.model_dump()
        else:
            if not (patch.title and patch.instruction):
                raise ValueError("New draft requires title and instruction.")
            payload = {
                "draft_id": patch.item_id,
                "title": patch.title,
                "instruction": patch.instruction,
                "depends_on_route": "",
                "depends_on_drafts": [],
                "depends_on_assets": [],
                "starts_from": "",
                "priority": patch.priority or "P1",
                "risk_level": patch.risk_level or "readonly",
                "automatable": True if patch.automatable is None else patch.automatable,
                "requires_human_confirmation": True if patch.requires_human_confirmation is None else patch.requires_human_confirmation,
                "success_criteria": patch.success_criteria or ["完成目标中的可见结果验证。"],
                "status": "draft",
            }
            original_payload = None

        simple_fields = [
            "execution_order",
            "title",
            "instruction",
            "status",
            "depends_on_route",
            "depends_on_drafts",
            "depends_on_assets",
            "priority",
            "risk_level",
            "automatable",
            "requires_human_confirmation",
            "starts_from",
            "preconditions",
            "success_criteria",
            "data_requirements",
            "tags",
            "notes",
        ]
        for field in simple_fields:
            value = getattr(patch, field)
            if value is not None:
                payload[field] = value

        legacy_step_contract_changed = bool(original_payload) and (
            (
                patch.instruction is not None
                and payload.get("instruction") != original_payload.get("instruction")
            )
            or (
                patch.success_criteria is not None
                and payload.get("success_criteria") != original_payload.get("success_criteria")
            )
        )
        if legacy_step_contract_changed:
            # SuiteItemPatchRequest remains a legacy aggregate-field contract.
            # Clearing stale canonical steps lets TestCaseDraft rebuild one
            # synchronized fallback step from the updated legacy fields.
            payload["steps"] = []

        semantic_fields = tuple(field for field in simple_fields if field not in {"status", "execution_order"})
        semantic_changed = bool(original_payload) and any(payload.get(field) != original_payload.get(field) for field in semantic_fields)
        if semantic_changed:
            payload.update(
                {
                    "status": "draft",
                    "verified_case_id": "",
                    "covered_by_route": "",
                    "plan_markdown": "",
                    "action_dsl": "",
                    "generated_code": "",
                    "runner_run_dir": "",
                    "last_error": "",
                }
            )
        return TestCaseDraft.model_validate(payload)

    def update_suite_items(self, request: SuiteUpdateRequest) -> dict[str, Any]:
        suite = load_suite_by_id(request.suite_id)
        if not suite:
            raise ValueError(f"Suite not found: {request.suite_id}")

        delete_route_ids = {item for item in request.delete_route_ids if item}
        delete_draft_ids = {item for item in request.delete_draft_ids if item}
        route_by_id = {route.route_id: route for route in suite.route_fragments}
        draft_by_id = {draft.draft_id: draft for draft in suite.drafts}

        patched_routes: dict[str, RouteFragment] = {}
        new_routes: list[RouteFragment] = []
        for patch in request.routes:
            existing = route_by_id.get(patch.item_id) if patch.item_id else None
            route = self._apply_route_patch(existing, patch)
            if existing:
                patched_routes[existing.route_id] = route
            else:
                new_routes.append(route)

        patched_drafts: dict[str, TestCaseDraft] = {}
        new_drafts: list[TestCaseDraft] = []
        for patch in request.drafts:
            existing = draft_by_id.get(patch.item_id) if patch.item_id else None
            draft = self._apply_draft_patch(existing, patch)
            if existing:
                patched_drafts[existing.draft_id] = draft
            else:
                new_drafts.append(draft)

        routes: list[RouteFragment] = []
        for route in suite.route_fragments:
            if route.route_id in delete_route_ids:
                continue
            updated = patched_routes.get(route.route_id, route)
            if updated.depends_on_route in delete_route_ids:
                updated = updated.model_copy(update={"depends_on_route": ""})
            routes.append(updated)
        routes.extend(new_routes)

        drafts: list[TestCaseDraft] = []
        for draft in suite.drafts:
            if draft.draft_id in delete_draft_ids:
                continue
            updated = patched_drafts.get(draft.draft_id, draft)
            updates: dict[str, Any] = {}
            if updated.depends_on_route in delete_route_ids:
                updates["depends_on_route"] = ""
            if any(item in delete_draft_ids for item in updated.depends_on_drafts):
                updates["depends_on_drafts"] = [item for item in updated.depends_on_drafts if item not in delete_draft_ids]
            if updates:
                updated = updated.model_copy(update=updates)
            drafts.append(updated)
        drafts.extend(new_drafts)

        saved = save_suite_draft(
            suite.model_copy(update={"route_fragments": routes, "drafts": drafts, "status": "draft"}),
            llm_provider=suite.llm_provider,
            llm_model=suite.llm_model,
        )
        if request.approve_after_edit:
            saved = self._approve_suite(
                SuiteApprovalRequest(
                    suite_id=saved.suite_id,
                    max_permission_mode=request.max_permission_mode,
                )
            )
        return {"suite": saved.model_dump(), "summary": self._suite_review_summary(saved)}

    def _approve_suite(self, request: SuiteApprovalRequest) -> TestSuiteDraft:
        suite = load_suite_by_id(request.suite_id)
        if not suite:
            raise ValueError(f"Suite not found: {request.suite_id}")
        max_permission_mode = bool(request.max_permission_mode)
        routes: list[RouteFragment] = []
        for route in suite.route_fragments:
            if request.approve_routes and route.status == "draft":
                routes.append(route.model_copy(update={"status": "approved"}))
            else:
                routes.append(route)
        drafts: list[TestCaseDraft] = []
        for draft in suite.drafts:
            allowed_risk = draft.risk_level != "blocked" if max_permission_mode else draft.risk_level == "readonly"
            if request.approve_drafts and draft.status == "draft" and draft.automatable and allowed_risk:
                drafts.append(draft.model_copy(update={"status": "approved"}))
            else:
                drafts.append(draft)
        skipped = [
            draft.draft_id
            for draft in drafts
            if draft.status == "draft" and (not draft.automatable or draft.risk_level == "blocked" or (draft.risk_level != "readonly" and not max_permission_mode))
        ]
        status = "partially_approved" if skipped else "approved"
        return save_suite_draft(
            suite.model_copy(update={"route_fragments": routes, "drafts": drafts, "status": status}),
            llm_provider=suite.llm_provider,
            llm_model=suite.llm_model,
        )

    def approve_suite(self, request: SuiteApprovalRequest) -> dict[str, Any]:
        saved = self._approve_suite(request)
        return {"suite": saved.model_dump(), "summary": self._suite_review_summary(saved)}

    def start_architect(
        self,
        request: ArchitectRequest,
        *,
        owner_client_id: str = "",
        artifact_refs: dict[str, Any] | None = None,
    ) -> JobStartResponse:
        case_id = self._case_id_for_request(
            instruction=request.instruction,
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            llm_provider=request.llm_provider,
            llm_model=request.llm_model,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        started = self._start_job(
            kind="architect",
            case_id=case_id,
            owner_client_id=owner_client_id,
            work=lambda job_id: self.run_architect(request, job_id=job_id),
        )
        if artifact_refs:
            self._update_job(started.job_id, artifact_refs=artifact_refs)
        return started

    def run_architect(self, request: ArchitectRequest, *, job_id: str = "") -> TestArchitectResult:
        runtime_credentials: dict[str, str] = {}
        if request.browser_discovery_required:
            if not request.platform_project_id.strip():
                raise RuntimeError("无法开始页面探索：没有收到平台项目编号。")
            if job_id:
                self._update_job(
                    job_id,
                    stage="page_discovery_login",
                    progress=self._stage_progress(job_id, 0.05),
                    message="正在使用所选环境和账号登录测试页面。",
                )
            try:
                gateway = PlatformHTTPGateway.from_environment(target_id=request.platform_target_id)
                runtime = _run_async(
                    gateway.resolve_runtime_context(
                        project_id=request.platform_project_id,
                        environment_id=request.platform_environment_id,
                        account_id=request.platform_account_id,
                        target_url=request.initial_url or "",
                    )
                )
            except Exception as exc:
                detail = redact_sensitive_text(str(exc) or type(exc).__name__)
                raise RuntimeError(f"无法准备登录后的页面探索：{detail}") from exc
            runtime_credentials = effective_runtime_credentials(runtime.runtime_env)
            request = request.model_copy(
                update={
                    "initial_url": runtime.base_url,
                    "platform_environment_id": runtime.environment_id,
                    "platform_account_id": runtime.account_id,
                }
            )
            if job_id:
                self._update_job(
                    job_id,
                    stage="page_discovery",
                    progress=self._stage_progress(job_id, 0.12),
                    message="登录配置已就绪，正在只读探索真实页面。",
                    artifact_refs={
                        "platform_environment_id": runtime.environment_id,
                        "platform_account_id": runtime.account_id,
                        "platform_runtime_base_url": runtime.base_url,
                        "platform_runtime_auth_strategy": runtime_credentials.get("TEST_AUTH_STRATEGY", "none"),
                        "platform_runtime_has_username": bool(runtime_credentials.get("TEST_USERNAME")),
                        "platform_runtime_has_password": bool(runtime_credentials.get("TEST_PASSWORD")),
                        "platform_runtime_has_fixed_security_code": any(
                            runtime_credentials.get(key)
                            for key in ("TEST_CAPTCHA", "TEST_SMS_CODE", "TEST_OTP", "TEST_MFA_CODE")
                        ),
                    },
                )
        case_id = self._case_id_for_request(
            instruction=request.instruction,
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        state = self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            llm_provider=request.llm_provider,
            llm_model=request.llm_model,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        state = self._update_case(
            state,
            stage="architect",
            message="正在根据真实页面拆分用例。" if request.browser_discovery_required else "Architect started.",
        )
        if job_id:
            self._update_job(
                job_id,
                stage="architect",
                progress=self._stage_progress(job_id, 0.2 if request.browser_discovery_required else 0.1),
                message=(
                    "正在根据登录后探索到的真实页面拆分用例。"
                    if request.browser_discovery_required
                    else "Architect is drafting suite and case candidates."
                ),
            )
        def run_split() -> TestArchitectResult:
            return _run_async(
                run_architect_agent(
                    instruction=request.instruction,
                    initial_url=request.initial_url,
                    llm_provider=request.llm_provider,
                    llm_model=request.llm_model,
                    max_drafts=request.max_drafts,
                    max_permission_mode=request.max_permission_mode,
                    isolated_context=request.isolated_context,
                    browser_discovery_required=request.browser_discovery_required,
                    runtime_credentials=runtime_credentials,
                ),
                cancel_event=self._cancel_event_for(job_id),
            )

        if request.browser_discovery_required:
            with scoped_runtime_credentials(runtime_credentials):
                result = run_split()
        else:
            result = run_split()
        self._raise_if_cancelled(job_id)
        artifact = save_run_artifact(
            stage="architect",
            result=result,
            initial_url=request.initial_url or "",
            instruction=request.instruction,
            llm_provider=request.llm_provider or "",
            llm_model=request.llm_model or "",
            case_id=case_id,
            extra={"suite_id": result.suite_id},
        )
        run_ids = [*state.run_ids, artifact.run_id]
        self._update_case(
            state,
            stage="architect_done" if result.success else "architect_failed",
            message=result.summary or result.error or "Architect finished.",
            suite_id=result.suite_id,
            run_ids=run_ids,
        )
        if job_id:
            self._update_job(
                job_id,
                stage="architect",
                progress=self._stage_progress(job_id, 0.25),
                message="Architect finished.",
                run_id=artifact.run_id,
                artifact_refs={"architect_run_dir": str(artifact.run_dir), "suite_id": result.suite_id},
            )
        return result

    def start_planner(self, request: PlannerRequest) -> JobStartResponse:
        case_id = self._case_id_for_request(
            instruction=request.instruction,
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            llm_provider=request.llm_provider,
            llm_model=request.llm_model,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        return self._start_job(kind="planner", case_id=case_id, work=lambda job_id: self.run_planner(request, job_id=job_id))

    def run_planner(self, request: PlannerRequest, *, job_id: str = "") -> PlannerRunResult:
        case_id = self._case_id_for_request(
            instruction=request.instruction,
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        state = self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            llm_provider=request.llm_provider,
            llm_model=request.llm_model,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        existing_plan = request.existing_plan or state.plan_markdown
        route_asset_ids: list[str] = []
        suite_id, suite_item_id = self._request_suite_item_refs(
            suite_id=request.suite_id,
            suite_item_id=request.suite_item_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        if request.resolve_route_assets and not route_asset_ids:
            route_asset_ids = self._route_asset_ids_for_suite_item(
                suite_id=suite_id,
                item_id=suite_item_id,
            )
        auth_context = _suite_item_auth_context_text(
            load_suite_by_id(suite_id) if suite_id else None,
            item_id=suite_item_id,
            fallback_instruction=request.instruction or state.requirement,
            global_instruction=state.requirement,
        )
        if request.resolve_route_assets and route_asset_ids:
            route_assets = expand_route_asset_chain(route_asset_ids)
            health_issue = route_asset_chain_health_issue(route_assets)
            if health_issue:
                route_asset_ids = []
                if job_id:
                    self._update_job(
                        job_id,
                        stage="route_assets",
                        progress=self._stage_progress(job_id, 0.18),
                        message=f"已跳过不健康的全局节点资产：{health_issue}",
                        level="warning",
                        case_id=case_id,
                        suite_id=suite_id,
                    )
            auth_conflict = route_asset_chain_auth_conflict(
                route_assets if route_asset_ids else [],
                auth_context or request.instruction or state.requirement,
            )
            if route_asset_ids and auth_conflict:
                route_asset_ids = []
                if job_id:
                    self._update_job(
                        job_id,
                        stage="route_assets",
                        progress=self._stage_progress(job_id, 0.18),
                        message=f"已跳过不兼容的全局节点资产：{auth_conflict}",
                        level="warning",
                        case_id=case_id,
                        suite_id=suite_id,
                    )
        prepared_case_context = request.prepared_case_context
        setup_action_dsl = request.setup_action_dsl
        route_asset_plan_markdown = ""
        route_asset_generated_code = ""
        if request.resolve_route_assets and route_asset_ids and not prepared_case_context:
            prepared_case_context = compose_asset_context_markdown(route_asset_ids)
        if request.resolve_route_assets and route_asset_ids and not setup_action_dsl:
            setup_action_dsl = compose_asset_action_dsl(route_asset_ids)
        setup_action_dsl, setup_auth_filter_note = _filter_setup_action_dsl_for_auth_context(
            setup_action_dsl,
            auth_context or request.instruction or state.requirement,
            existing_plan,
        )
        if setup_auth_filter_note:
            prepared_case_context = ""
            route_asset_ids = []
            if job_id:
                self._update_job(
                    job_id,
                    stage="route_assets",
                    progress=self._stage_progress(job_id, 0.18),
                    message=setup_auth_filter_note,
                    level="warning",
                    case_id=case_id,
                    suite_id=suite_id,
                )
        if request.resolve_route_assets and route_asset_ids:
            route_asset_plan_markdown = compose_asset_plan_markdown(route_asset_ids)
            route_asset_generated_code, _ = self._route_asset_generated_code(
                route_asset_ids,
                instruction=request.instruction or state.requirement,
                initial_url=request.initial_url if request.initial_url is not None else state.initial_url,
            )
            if not existing_plan:
                existing_plan = route_asset_plan_markdown
        if request.resolve_route_assets and route_asset_ids and (prepared_case_context or setup_action_dsl):
            mark_route_assets_used(route_asset_ids)
            state = self._update_case(
                state,
                stage="route_assets",
                message="Route assets selected automatically.",
                route_asset_ids=route_asset_ids,
                plan_markdown=state.plan_markdown or route_asset_plan_markdown,
                action_dsl=state.action_dsl or setup_action_dsl,
                generated_code=(
                    route_asset_generated_code
                    if self._route_asset_code_needs_refresh(state.generated_code)
                    else state.generated_code or route_asset_generated_code
                ),
                **self._suite_item_state_updates(suite_id=suite_id, item_id=suite_item_id),
            )
        state = self._update_case(state, stage="planner", message="Planner started.")
        if job_id:
            self._update_job(
                job_id,
                stage="planner",
                progress=self._stage_progress(job_id, 0.1),
                message="Planner is observing the target and drafting a plan.",
                artifact_refs=browser_visibility_snapshot(request.browser_headless),
            )
        planner_attempts: list[PlannerRunResult] = []
        max_live_attempts = 2
        setup_reexplore_used = False
        for attempt_index in range(1, max_live_attempts + 1):
            result = _run_async(
                run_planner_agent(
                    instruction=request.instruction,
                    initial_url=request.initial_url,
                    llm_provider=request.llm_provider,
                    llm_model=request.llm_model,
                    existing_plan=existing_plan,
                    revision_feedback=request.revision_feedback,
                    browser_headless=request.browser_headless,
                    explorer_enabled=request.explorer_enabled,
                    prepared_case_context=prepared_case_context,
                    setup_action_dsl=setup_action_dsl,
                    generation_context=render_platform_generation_context(
                        request.generation_context,
                        include_source=False,
                    ),
                    max_permission_mode=request.max_permission_mode,
                    allow_security_challenges=request.allow_security_challenges,
                ),
                cancel_event=self._cancel_event_for(job_id),
            )
            self._raise_if_cancelled(job_id)
            planner_attempts.append(result)
            if result.plan_markdown or not _planner_failure_is_transient_mcp(result):
                break
            if attempt_index < max_live_attempts and job_id:
                self._update_job(
                    job_id,
                    stage="planner",
                    progress=self._stage_progress(job_id, 0.22),
                    message=(
                        "Planner live 探索遇到临时 MCP/浏览器问题，正在重启 Playwright MCP 会话后自动重试。"
                        f"原因：{_planner_failure_reason(result)}"
                    ),
                    level="warning",
                    case_id=case_id,
                    suite_id=suite_id,
                )

        if (
            not result.plan_markdown
            and setup_action_dsl.strip()
            and _planner_failure_is_setup_blocker(result)
        ):
            setup_failure_reason = _planner_failure_reason(result)
            failed_asset_id = _route_asset_id_for_setup_failure(route_asset_ids, setup_failure_reason)
            if failed_asset_id:
                mark_route_asset_validation_failed(
                    failed_asset_id,
                    reason=setup_failure_reason,
                    job_id=job_id,
                )
            if request.allow_setup_failure_reexplore and request.explorer_enabled:
                setup_reexplore_used = True
                recovery_setup_action_dsl = _runtime_login_recovery_setup_action_dsl(
                    setup_action_dsl
                )
                if job_id:
                    self._update_job(
                        job_id,
                        stage="planner",
                        progress=self._stage_progress(job_id, 0.26),
                        message=(
                            "全局节点 setup 校验失败，已移除失效的登录后导航；"
                            + (
                                "Planner 将在新会话中保留平台运行时登录后重新 live 探索。"
                                if recovery_setup_action_dsl
                                else "Planner 将从初始 URL 重新 live 探索。"
                            )
                            + f"原因：{setup_failure_reason}"
                        ),
                        level="warning",
                        case_id=case_id,
                        suite_id=suite_id,
                        artifact_refs={
                            "route_asset_validation_failed_asset_id": failed_asset_id,
                            "route_asset_validation_failure_reason": setup_failure_reason,
                            "planner_setup_reexplore_used": True,
                        },
                    )
                reexplore_result = _run_async(
                    run_planner_agent(
                        instruction=request.setup_reexplore_instruction or request.instruction,
                        initial_url=request.initial_url,
                        llm_provider=request.llm_provider,
                        llm_model=request.llm_model,
                        existing_plan=request.existing_plan,
                        revision_feedback=(
                            "\n\n".join(
                                part
                                for part in (
                                    request.revision_feedback,
                                    (
                                        "Reusable setup replay failed before Planner could reach the prepared checkpoint. "
                                        + (
                                            "Retry only the run-scoped login prefix in the fresh MCP session, then rediscover the post-login navigation live."
                                            if recovery_setup_action_dsl
                                            else "Ignore the stale setup Action DSL for this recovery attempt and rediscover the complete login/navigation path live."
                                        )
                                    ),
                                )
                                if part
                            )
                        ),
                        browser_headless=request.browser_headless,
                        explorer_enabled=request.explorer_enabled,
                        prepared_case_context="",
                        setup_action_dsl=recovery_setup_action_dsl,
                        generation_context=render_platform_generation_context(
                            request.generation_context,
                            include_source=False,
                        ),
                        max_permission_mode=request.max_permission_mode,
                        allow_security_challenges=request.allow_security_challenges,
                    ),
                    cancel_event=self._cancel_event_for(job_id),
                )
                self._raise_if_cancelled(job_id)
                result = reexplore_result.model_copy(
                    update={
                        "steps": [
                            *result.steps,
                            (
                                "Planner setup validation failed; Planner retried live exploration from the initial URL "
                                + (
                                    "with only the run-scoped login prefix."
                                    if recovery_setup_action_dsl
                                    else "without reusable setup DSL."
                                )
                            ),
                            *reexplore_result.steps,
                        ],
                        "setup_reexplore_used": True,
                        "planner_live_observed": bool(reexplore_result.plan_markdown),
                        "confidence": "normal",
                    }
                )
            elif job_id:
                self._update_job(
                    job_id,
                    stage="planner",
                    progress=self._stage_progress(job_id, 0.26),
                    message=(
                        "全局节点 setup 校验失败，且当前项不允许从初始 URL 降级探索；Planner 已阻断。"
                        f"原因：{setup_failure_reason}"
                    ),
                    level="error",
                    case_id=case_id,
                    suite_id=suite_id,
                    artifact_refs={
                        "route_asset_validation_failed_asset_id": failed_asset_id,
                        "route_asset_validation_failure_reason": setup_failure_reason,
                        "planner_setup_reexplore_used": False,
                    },
                )

        if result.plan_markdown and setup_action_dsl.strip() and route_asset_ids and not setup_reexplore_used:
            for asset in expand_route_asset_chain(route_asset_ids):
                mark_route_asset_validation_passed(asset.asset_id)

        has_recovery_context = bool(prepared_case_context.strip() or setup_action_dsl.strip())
        if (
            not result.plan_markdown
            and _planner_failure_is_transient_mcp(result)
            and (has_recovery_context or request.allow_recovery_without_assets)
            and request.allow_planner_recovery_fallback
        ):
            recovery_reason = _planner_failure_reason(result)
            recovery_plan = recovery_plan_markdown_from_context(
                task=TestTask(
                    instruction=request.instruction,
                    initial_url=request.initial_url,
                    llm_provider=request.llm_provider or "",
                    llm_model=request.llm_model or "",
                ),
                prepared_case_context=prepared_case_context,
                setup_action_dsl=setup_action_dsl,
                reason=recovery_reason,
                recovery_feedback=request.revision_feedback or "",
            )
            attempt_messages = [
                f"Planner live attempt {index} failed: {_planner_failure_reason(attempt)}"
                for index, attempt in enumerate(planner_attempts, start=1)
            ]
            result = PlannerRunResult(
                success=True,
                plan_markdown=recovery_plan,
                steps=[
                    *attempt_messages,
                    "Planner recovery generated a Generator-compatible plan from platform context and the user goal.",
                    "Runner must still execute the resulting Playwright flow from the beginning; this recovery does not mark login/navigation as passed.",
                ],
                error=None,
                connected=planner_attempts[-1].connected if planner_attempts else False,
                tool_names=planner_attempts[-1].tool_names if planner_attempts else [],
                planner_live_observed=False,
                planner_recovery_used=True,
                confidence="low",
            )
            if job_id:
                self._update_job(
                    job_id,
                    stage="planner",
                    progress=self._stage_progress(job_id, 0.35),
                    message=(
                        "Planner live 探索连续失败；已基于"
                        f"{'全局节点上下文和' if has_recovery_context else ''}当前目标生成恢复计划，继续进入 Generator/Runner。"
                        f"原因：{recovery_reason}"
                    ),
                    level="warning",
                    case_id=case_id,
                    suite_id=suite_id,
                    artifact_refs={
                        "planner_recovery_used": True,
                        "planner_recovery_reason": recovery_reason,
                        "planner_live_observed": False,
                        "planner_confidence": "low",
                    },
                )
        planner_recovery_used = _planner_recovery_used(result)
        result = result.model_copy(
            update={
                "planner_live_observed": bool(result.plan_markdown and not planner_recovery_used),
                "planner_recovery_used": planner_recovery_used,
                "setup_reexplore_used": bool(result.setup_reexplore_used or setup_reexplore_used),
                "confidence": "low" if planner_recovery_used else result.confidence or "normal",
            }
        )
        artifact = save_run_artifact(
            stage="planner",
            result=result,
            initial_url=request.initial_url or "",
            instruction=request.instruction,
            llm_provider=request.llm_provider or "",
            llm_model=request.llm_model or "",
            case_id=case_id,
            plan_markdown=result.plan_markdown,
        )
        run_ids = [*state.run_ids, artifact.run_id]
        self._update_case(
            state,
            stage="planned" if result.success else "planner_failed",
            message="Planner produced a plan." if result.plan_markdown else result.error or "Planner finished without a plan.",
            plan_markdown=result.plan_markdown or state.plan_markdown,
            run_ids=run_ids,
        )
        if job_id:
            context_refs = _context_budget_artifact_refs(
                "planner",
                result,
                case_id=case_id,
                suite_item_id=suite_item_id,
            )
            planner_recovery_used = _planner_recovery_used(result)
            self._update_job(
                job_id,
                stage="planner",
                progress=self._stage_progress(job_id, 0.45),
                message="Planner finished." + _context_budget_message_suffix(context_refs),
                run_id=artifact.run_id,
                artifact_refs={
                    "planner_run_dir": str(artifact.run_dir),
                    "planner_live_observed": result.planner_live_observed,
                    "planner_recovery_used": result.planner_recovery_used,
                    "planner_setup_reexplore_used": result.setup_reexplore_used,
                    "planner_confidence": result.confidence,
                    **context_refs,
                },
            )
        return result

    def save_plan(self, request: SavePlanRequest) -> CaseState:
        case_id = self._case_id_for_request(
            instruction=request.instruction or request.plan_markdown[:120],
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        state = self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        state = self._update_case(
            state,
            stage="plan_saved",
            message="Platform-edited plan saved.",
            plan_markdown=request.plan_markdown,
        )
        return state

    def resolve_route_asset_artifacts(self, request: RouteAssetArtifactsRequest) -> RouteAssetArtifactsResponse:
        if not AGENT_ROUTE_ASSET_REUSE_ENABLED:
            return RouteAssetArtifactsResponse(
                case_id=request.case_id,
                source="none",
                next_step=(
                    "Agent-side route asset reuse is disabled. Pass direct parent nodes "
                    "through generation_context and run Planner -> Generator."
                ),
                warnings=["Agent-owned route assets are no longer read or written."],
            )
        case_id = ""
        state: CaseState | None = None
        if request.case_id or request.instruction.strip() or request.platform_case_id or request.platform_suite_id:
            case_id = self._case_id_for_request(
                instruction=request.instruction,
                initial_url=request.initial_url,
                case_id=request.case_id,
                platform_project_id=request.platform_project_id,
                platform_suite_id=request.platform_suite_id,
                platform_case_id=request.platform_case_id,
            )
            state = self._ensure_case_state(
                case_id=case_id,
                instruction=request.instruction,
                initial_url=request.initial_url,
                platform_project_id=request.platform_project_id,
                platform_suite_id=request.platform_suite_id,
                platform_case_id=request.platform_case_id,
            )

        source: str = "none"
        route_asset_ids = list(request.route_asset_ids)
        suite_id, suite_item_id = self._request_suite_item_refs(
            suite_id=request.suite_id or (state.suite_id if state else ""),
            suite_item_id=request.suite_item_id or (state.draft_id if state else "") or (state.route_id if state else ""),
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        if route_asset_ids:
            source = "explicit_assets"
        if not route_asset_ids and state and state.route_asset_ids:
            route_asset_ids = list(state.route_asset_ids)
            source = "case_state"
        if not route_asset_ids:
            route_asset_ids = self._route_asset_ids_for_suite_item(suite_id=suite_id, item_id=suite_item_id)
            if route_asset_ids:
                source = "suite_item"
        auth_context = _suite_item_auth_context_text(
            load_suite_by_id(suite_id) if suite_id else None,
            item_id=suite_item_id,
            fallback_instruction=request.instruction or (state.requirement if state else ""),
            global_instruction=state.requirement if state else request.instruction,
        )
        if not route_asset_ids and request.instruction.strip():
            matches = match_route_asset_records(
                request.initial_url,
                request.instruction,
                limit=max(1, request.match_limit),
                auth_instruction=auth_context,
            )
            for match in matches:
                candidate_ids = [match.asset.asset_id]
                if compose_asset_action_dsl(candidate_ids).strip():
                    route_asset_ids = candidate_ids
                    source = "matched_assets"
                    break

        warnings: list[str] = []
        if route_asset_ids:
            assets_for_checks = expand_route_asset_chain(route_asset_ids)
            health_issue = route_asset_chain_health_issue(assets_for_checks)
            if health_issue:
                warnings.append(f"Skipped unhealthy route assets: {health_issue}")
                route_asset_ids = []
                source = "none"
            auth_conflict = route_asset_chain_auth_conflict(
                assets_for_checks if route_asset_ids else [],
                auth_context or request.instruction or (state.requirement if state else ""),
            )
            if route_asset_ids and auth_conflict:
                warnings.append(f"Skipped incompatible route assets: {auth_conflict}")
                route_asset_ids = []
                source = "none"
            intent_conflict = route_asset_chain_intent_conflict(
                assets_for_checks if route_asset_ids else [],
                request.instruction or (state.requirement if state else ""),
            )
            if route_asset_ids and intent_conflict:
                warnings.append(f"Skipped route assets absent from the Test Goal: {intent_conflict}")
                route_asset_ids = []
                source = "none"

        assets = expand_route_asset_chain(route_asset_ids)
        expanded_ids = [asset.asset_id for asset in assets]
        missing_ids = [asset_id for asset_id in route_asset_ids if asset_id not in expanded_ids]
        if missing_ids:
            warnings.append(f"Route asset IDs were not found or are archived: {', '.join(missing_ids)}.")
        prepared_context = compose_asset_context_markdown(route_asset_ids)
        plan_markdown = compose_asset_plan_markdown(route_asset_ids)
        setup_action_dsl = compose_asset_action_dsl(route_asset_ids)
        if route_asset_ids and not setup_action_dsl.strip():
            warnings.append("Selected route assets do not yet form a complete Action DSL chain.")

        generated_code = ""
        if request.include_generated_code and setup_action_dsl.strip():
            generated_code, render_warnings = self._route_asset_generated_code(
                route_asset_ids,
                instruction=request.instruction or (state.requirement if state else "") or "reused route asset flow",
                initial_url=request.initial_url if request.initial_url is not None else (state.initial_url if state else None),
            )
            warnings.extend(render_warnings)

        has_plan = bool(plan_markdown.strip())
        has_action_dsl = bool(setup_action_dsl.strip())
        has_generated_code = bool(generated_code.strip())
        can_run_runner = has_action_dsl and has_generated_code
        if can_run_runner:
            next_step = "Runner can be started from the resolved generated_code, or Generator can extend it with case-specific steps."
        elif has_action_dsl:
            next_step = "Generator should render code from the resolved setup Action DSL before Runner."
        elif route_asset_ids:
            next_step = "Run or repair the missing route asset chain before using it as automatic setup."
        else:
            next_step = "No route asset chain was resolved; run Planner/Generator normally or provide route_asset_ids."

        if route_asset_ids and request.mark_used:
            mark_route_assets_used(route_asset_ids)

        if state and request.persist_to_case_state:
            suite_id, suite_item_id = self._request_suite_item_refs(
                suite_id=request.suite_id,
                suite_item_id=request.suite_item_id,
                platform_suite_id=request.platform_suite_id,
                platform_case_id=request.platform_case_id,
            )
            updates: dict[str, Any] = {
                "route_asset_ids": route_asset_ids,
                "plan_markdown": state.plan_markdown or plan_markdown,
                "action_dsl": state.action_dsl or setup_action_dsl,
                "generated_code": (
                    generated_code
                    if self._route_asset_code_needs_refresh(state.generated_code)
                    else state.generated_code or generated_code
                ),
                **self._suite_item_state_updates(suite_id=suite_id, item_id=suite_item_id),
            }
            self._update_case(
                state,
                stage="route_assets",
                message="Route asset artifacts resolved for platform use.",
                **updates,
            )

        return RouteAssetArtifactsResponse(
            route_asset_ids=route_asset_ids,
            assets=[asset.model_dump() for asset in assets],
            source=source,  # type: ignore[arg-type]
            prepared_context=prepared_context,
            plan_markdown=plan_markdown,
            setup_action_dsl=setup_action_dsl,
            generated_code=generated_code,
            has_plan=has_plan,
            has_action_dsl=has_action_dsl,
            has_generated_code=has_generated_code,
            can_run_runner=can_run_runner,
            next_step=next_step,
            warnings=warnings,
            case_id=case_id,
        )

    def start_generator(self, request: GeneratorRequest) -> JobStartResponse:
        case_id = self._case_id_for_request(
            instruction=request.instruction,
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            llm_provider=request.llm_provider,
            llm_model=request.llm_model,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_scenario_id=request.platform_scenario_id,
            platform_case_id=request.platform_case_id,
            platform_writeback_case_id=request.platform_writeback_case_id,
            platform_writeback_enabled=request.platform_writeback_enabled,
        )
        return self._start_job(kind="generator", case_id=case_id, work=lambda job_id: self.run_generator(request, job_id=job_id))

    def run_generator(self, request: GeneratorRequest, *, job_id: str = "") -> GeneratedTestResult:
        case_id = self._case_id_for_request(
            instruction=request.instruction,
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        state = self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            llm_provider=request.llm_provider,
            llm_model=request.llm_model,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_scenario_id=request.platform_scenario_id,
            platform_case_id=request.platform_case_id,
            platform_writeback_case_id=request.platform_writeback_case_id,
            platform_writeback_enabled=request.platform_writeback_enabled,
        )
        state = self._ensure_platform_case_for_generator(state, request, job_id=job_id)
        approved_plan = request.approved_plan or state.plan_markdown
        route_asset_ids: list[str] = []
        suite_id, suite_item_id = self._request_suite_item_refs(
            suite_id=request.suite_id,
            suite_item_id=request.suite_item_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        if request.resolve_route_assets and not route_asset_ids:
            route_asset_ids = self._route_asset_ids_for_suite_item(
                suite_id=suite_id,
                item_id=suite_item_id,
            )
        auth_context = _suite_item_auth_context_text(
            load_suite_by_id(suite_id) if suite_id else None,
            item_id=suite_item_id,
            fallback_instruction=request.instruction or state.requirement,
            global_instruction=state.requirement,
        )
        if request.resolve_route_assets and route_asset_ids:
            auth_conflict = route_asset_chain_auth_conflict(
                expand_route_asset_chain(route_asset_ids),
                auth_context or request.instruction or state.requirement,
            )
            if auth_conflict:
                route_asset_ids = []
                if job_id:
                    self._update_job(
                        job_id,
                        stage="route_assets",
                        progress=self._stage_progress(job_id, 0.52),
                        message=f"Generator 已跳过不兼容的全局节点资产：{auth_conflict}",
                        level="warning",
                        case_id=case_id,
                        suite_id=suite_id,
                    )
        setup_context = request.setup_context
        setup_action_dsl = request.setup_action_dsl
        route_asset_generated_code = ""
        if request.resolve_route_assets and route_asset_ids:
            if not setup_context:
                setup_context = compose_asset_context_markdown(route_asset_ids)
            if not setup_action_dsl:
                setup_action_dsl = compose_asset_action_dsl(route_asset_ids)
            if not approved_plan:
                approved_plan = compose_asset_plan_markdown(route_asset_ids)
            route_asset_generated_code, _ = self._route_asset_generated_code(
                route_asset_ids,
                instruction=request.instruction or state.requirement,
                initial_url=request.initial_url if request.initial_url is not None else state.initial_url,
            )
            if setup_context or setup_action_dsl:
                mark_route_assets_used(route_asset_ids)
                state = self._update_case(
                    state,
                    stage="route_assets",
                    message="Route assets selected automatically.",
                    route_asset_ids=route_asset_ids,
                    plan_markdown=state.plan_markdown or approved_plan,
                    action_dsl=state.action_dsl or setup_action_dsl,
                    generated_code=(
                        route_asset_generated_code
                        if self._route_asset_code_needs_refresh(state.generated_code)
                        else state.generated_code or route_asset_generated_code
                    ),
                    **self._suite_item_state_updates(suite_id=suite_id, item_id=suite_item_id),
                )
        state = self._update_case(state, stage="generator", message="Generator started.")
        if job_id:
            self._update_job(
                job_id,
                stage="generator",
                progress=self._stage_progress(job_id, 0.55),
                message="Generator is creating Action DSL and Playwright code.",
                artifact_refs={
                    **browser_visibility_snapshot(request.browser_headless),
                    "generator_live_verification_requested": request.verify_with_runner,
                },
            )
        result = _run_async(
            run_generator_agent(
                instruction=request.instruction,
                initial_url=request.initial_url,
                llm_provider=request.llm_provider,
                llm_model=request.llm_model,
                approved_plan=approved_plan,
                verify_with_runner=request.verify_with_runner,
                case_id=case_id,
                browser_headless=request.browser_headless,
                setup_action_dsl=setup_action_dsl,
                setup_context=setup_context,
                generation_context=render_platform_generation_context(
                    request.generation_context,
                    include_source=True,
                ),
                recovery_dossier=request.recovery_dossier,
            ),
            cancel_event=self._cancel_event_for(job_id),
        )
        self._raise_if_cancelled(job_id)
        artifact = save_run_artifact(
            stage="generator",
            result=result,
            initial_url=request.initial_url or "",
            instruction=request.instruction,
            llm_provider=request.llm_provider or "",
            llm_model=request.llm_model or "",
            case_id=case_id,
            plan_markdown=approved_plan,
            generated_code=result.code,
            extra={"action_dsl_available": bool(result.action_dsl)},
        )
        run_ids = [*state.run_ids, artifact.run_id]
        state = self._update_case(
            state,
            stage="generated" if result.success else "generator_failed",
            message=result.summary or result.error or "Generator finished.",
            plan_markdown=approved_plan,
            action_dsl=result.action_dsl or state.action_dsl,
            generated_code=result.code or state.generated_code,
            generated_code_origin="generator" if result.code else state.generated_code_origin,
            run_ids=run_ids,
        )
        if result.code:
            state = self._save_platform_case_source(
                state,
                source=result.code,
                change_summary="Agent generated initial source",
                enabled=request.platform_writeback_enabled,
                job_id=job_id,
            )
        if job_id:
            context_refs = _context_budget_artifact_refs(
                "generator",
                result,
                case_id=case_id,
                suite_item_id=suite_item_id,
            )
            self._update_job(
                job_id,
                stage="generator",
                progress=self._stage_progress(job_id, 0.7),
                message="Generator finished." + _context_budget_message_suffix(context_refs),
                run_id=artifact.run_id,
                artifact_refs={"generator_run_dir": str(artifact.run_dir), **context_refs},
            )
        return result

    def save_generated_code(self, request: SaveGeneratedCodeRequest) -> CaseState:
        case_id = self._case_id_for_request(
            instruction=request.instruction or request.generated_code[:120],
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        state = self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
            platform_writeback_case_id=request.platform_writeback_case_id,
            platform_writeback_enabled=request.platform_writeback_enabled,
        )
        state = self._update_case(
            state,
            stage="generated_code_saved",
            message="Platform-edited generated code saved.",
            generated_code=request.generated_code,
            generated_code_origin="manual",
            action_dsl=request.action_dsl or state.action_dsl,
        )
        state = self._save_platform_case_source(
            state,
            source=request.generated_code,
            change_summary="Agent saved edited source",
            enabled=request.platform_writeback_enabled or state.platform_writeback_enabled,
        )
        return state

    def start_case_run(self, request: RunnerRequest) -> JobStartResponse:
        case_id = self._case_id_for_request(
            instruction=request.instruction,
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        return self._start_job(kind="runner", case_id=case_id, work=lambda job_id: self.run_runner(request, job_id=job_id))

    def run_runner(self, request: RunnerRequest, *, job_id: str = "") -> RunnerResult:
        case_id = self._case_id_for_request(
            instruction=request.instruction,
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        state = self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        instruction = request.instruction or state.requirement
        business_requirement = state.requirement or request.instruction
        initial_url = request.initial_url if request.initial_url is not None else state.initial_url
        generated_code = request.generated_code or state.generated_code
        generated_code_origin = (request.generated_code_origin or state.generated_code_origin or "").strip().lower()
        if request.generated_code.strip() and request.generated_code.strip() != state.generated_code.strip():
            generated_code_origin = (request.generated_code_origin or "request").strip().lower()
        plan_markdown = request.plan_markdown or state.plan_markdown
        action_dsl = request.action_dsl or state.action_dsl
        supplied_manifest = request.immutable_manifest
        stored_manifest = state.immutable_manifest
        immutable_manifest = (
            stored_manifest
            or supplied_manifest
            or build_immutable_expectation_manifest(requirement=business_requirement)
        )
        recovered_requirement = _manifest_requirement_candidate(
            immutable_manifest,
            business_requirement,
            request.instruction,
        )
        if recovered_requirement and recovered_requirement != state.requirement:
            state = self._update_case(
                state,
                stage="intent_manifest_reconciled",
                message="Runtime-only authentication context was removed before Runner validation.",
                requirement=recovered_requirement,
                harness_event_data={
                    "event_type": "intent_manifest_reconciled",
                    "decision": "preserve_frozen_business_requirement",
                    "reason": "The incoming instruction contained execution-only runtime auth context; the frozen requirement hash matched the recovered original goal.",
                    "internal_only": True,
                },
            )
            business_requirement = recovered_requirement
        manifest_conflict_error = ""
        if stored_manifest is not None and supplied_manifest is not None:
            stored_payload = stored_manifest.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
            supplied_payload = supplied_manifest.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
            if stored_payload != supplied_payload:
                manifest_conflict_error = (
                    "IMMUTABLE_INTENT_MANIFEST_CONFLICT: Runner request attempted "
                    "to replace the manifest already frozen for this case."
                )
        unknown_failure_policy = request.unknown_failure_policy or (
            "stop"
            if request.platform_case_id or state.platform_case_id
            else "single_diagnostic_heal"
        )
        if state.immutable_manifest is None:
            state = self._update_case(
                state,
                stage="intent_manifest_frozen",
                message="Original business intent was frozen before Runner/Healer recovery.",
                immutable_manifest=immutable_manifest,
                harness_event_data={
                    "event_type": "intent_manifest_frozen",
                    "decision": "freeze_original_business_intent",
                    "reason": "All executable candidates must preserve the same requirement hash and protected expectations.",
                    "internal_only": True,
                },
            )
        route_asset_ids: list[str] = []
        suite_id, suite_item_id = self._request_suite_item_refs(
            suite_id=state.suite_id,
            suite_item_id=state.draft_id or state.route_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        if request.resolve_route_assets and not route_asset_ids:
            route_asset_ids = self._route_asset_ids_for_suite_item(suite_id=suite_id, item_id=suite_item_id)
        if request.resolve_route_assets and route_asset_ids:
            if not plan_markdown:
                plan_markdown = compose_asset_plan_markdown(route_asset_ids)
            if not action_dsl:
                action_dsl = compose_asset_action_dsl(route_asset_ids)
            if not generated_code or self._route_asset_code_needs_refresh(generated_code):
                generated_code, _ = self._route_asset_generated_code(
                    route_asset_ids,
                    instruction=instruction,
                    initial_url=initial_url,
                )
            state = self._update_case(
                state,
                stage="route_assets",
                message="Route asset artifacts prepared for Runner.",
                route_asset_ids=route_asset_ids,
                plan_markdown=state.plan_markdown or plan_markdown,
                action_dsl=state.action_dsl or action_dsl,
                generated_code=(
                    generated_code
                    if self._route_asset_code_needs_refresh(state.generated_code)
                    else state.generated_code or generated_code
                ),
                generated_code_origin=(
                    "action_dsl"
                    if generated_code and self._route_asset_code_needs_refresh(state.generated_code)
                    else state.generated_code_origin or generated_code_origin
                ),
                **self._suite_item_state_updates(suite_id=suite_id, item_id=suite_item_id),
            )
            generated_code_origin = (state.generated_code_origin or generated_code_origin).strip().lower()

        preflight_error = manifest_conflict_error
        if manifest_conflict_error:
            state = self._update_case(
                state,
                stage="intent_validation_rejected",
                message="Runner rejected a replacement for the frozen intent manifest.",
                harness_event_data={
                    "event_type": "validation_rejected",
                    "decision": "reject_manifest_replacement",
                    "reason": manifest_conflict_error,
                    "internal_only": True,
                },
            )
        if job_id:
            self._update_job(
                job_id,
                stage="generator",
                progress=self._stage_progress(job_id, 0.72),
                message="FINAL_DSL_VALIDATION_STARTED",
            )
        if action_dsl.strip():
            try:
                dsl_issues = validate_final_action_plan(parse_action_plan_json(action_dsl))
            except ValueError as exc:
                dsl_issues = [str(exc)]
            if dsl_issues:
                preflight_error = (
                    "Runner could not render the current Action DSL: "
                    "FINAL_DSL_VALIDATION_REJECTED: " + " ".join(dsl_issues)
                )
                if job_id:
                    self._update_job(
                        job_id,
                        stage="healer",
                        progress=self._stage_progress(job_id, 0.73),
                        message="FINAL_DSL_VALIDATION_REJECTED",
                        level="warning",
                    )
            elif job_id:
                self._update_job(
                    job_id,
                    stage="generator",
                    progress=self._stage_progress(job_id, 0.73),
                    message="FINAL_DSL_VALIDATION_PASSED",
                )

        # Action DSL is the platform's canonical contract. Regenerate non-manual code
        # here so legacy persisted TypeScript cannot bypass a repaired shared helper.
        if not preflight_error and action_dsl.strip() and generated_code_origin not in {"manual", "healer", "request"}:
            try:
                canonical_code = _render_action_dsl_code(
                    action_dsl=action_dsl,
                    instruction=instruction,
                    initial_url=initial_url,
                )
            except (TypeError, ValueError) as exc:
                preflight_error = f"Runner could not render the current Action DSL: {exc}"
                generated_code = ""
            else:
                if canonical_code.strip():
                    generated_code = canonical_code
                    generated_code_origin = "action_dsl"
                    state = self._update_case(
                        state,
                        stage="runner_code_normalized",
                        message="Runner normalized generated code from the current Action DSL.",
                        action_dsl=action_dsl,
                        generated_code=generated_code,
                        generated_code_origin=generated_code_origin,
                    )
        if not preflight_error and not generated_code.strip() and action_dsl.strip():
            try:
                generated_code = _render_action_dsl_code(
                    action_dsl=action_dsl,
                    instruction=instruction,
                    initial_url=initial_url,
                )
            except (TypeError, ValueError) as exc:
                preflight_error = f"Runner could not render the current Action DSL: {exc}"
                generated_code = ""
            if generated_code.strip():
                state = self._update_case(
                    state,
                    stage="runner_code_rendered",
                    message="Generated Playwright code rendered from Action DSL for Runner.",
                    action_dsl=action_dsl,
                    generated_code=generated_code,
                    generated_code_origin="action_dsl",
                )
        if not preflight_error:
            manifest_error = validate_immutable_manifest(
                immutable_manifest,
                requirement=business_requirement,
                candidate_dsl=action_dsl,
                candidate_code=generated_code,
            )
            if manifest_error:
                preflight_error = "IMMUTABLE_INTENT_VALIDATION_REJECTED: " + manifest_error
                state = self._update_case(
                    state,
                    stage="intent_validation_rejected",
                    message="Runner rejected executable code that changed the frozen business intent.",
                    immutable_manifest=immutable_manifest,
                    harness_event_data={
                        "event_type": "validation_rejected",
                        "decision": "reject_before_runner",
                        "reason": manifest_error,
                        "before_code_hash": code_hash(state.generated_code),
                        "after_code_hash": code_hash(generated_code),
                        "internal_only": True,
                    },
                )
        if not preflight_error:
            state = self._update_case(state, stage="runner", message="Runner started.")
        if job_id and not preflight_error:
            self._update_job(
                job_id,
                stage="runner",
                progress=self._stage_progress(job_id, 0.75),
                message="Runner is executing Playwright Test.",
                artifact_refs=browser_visibility_snapshot(request.browser_headless),
            )
        if preflight_error:
            result = RunnerResult(
                success=False,
                summary="Runner rejected the Action DSL before Playwright started.",
                error=preflight_error,
                steps=[
                    "Runner preflight rejected the current Action DSL before Playwright launched.",
                    "Generator or Healer must produce schema-valid Action DSL before Runner can execute it.",
                ],
            )
        else:
            result = run_runner_agent(
                instruction=instruction,
                initial_url=initial_url,
                generated_code=generated_code,
                case_id=case_id,
                browser_headless=request.browser_headless,
                runtime_env=runtime_credentials_from_action_dsl(action_dsl),
                cancel_event=self._cancel_event_for(job_id),
            )
        if "FINAL_TS_VALIDATION_REJECTED" in (result.error or "") and job_id:
            self._update_job(
                job_id,
                stage="healer",
                progress=self._stage_progress(job_id, 0.73),
                message="FINAL_TS_VALIDATION_REJECTED",
                level="warning",
            )
        self._raise_if_cancelled(job_id)
        failure_context = _failure_context_from_runner(result)
        artifact = save_run_artifact(
            stage="runner",
            result=result,
            initial_url=initial_url or "",
            instruction=instruction,
            llm_provider=request.llm_provider or "none",
            llm_model=request.llm_model or "playwright",
            case_id=case_id,
            source_case_id=request.source_case_id,
            plan_markdown=plan_markdown,
            generated_code=generated_code,
            failure_context=failure_context,
        )
        archived_result = read_json(artifact.result_path)
        archived_path_fields = {
            field: archived_result[field]
            for field in (
                "trace_paths",
                "screenshots",
                "videos",
                "error_context_paths",
                "page_snapshot_paths",
                "active_page_contexts",
                "failure_diagnostics",
            )
            if field in archived_result
        }
        if archived_path_fields:
            result = RunnerResult.model_validate(
                {
                    **result.model_dump(mode="python"),
                    **archived_path_fields,
                }
            )
        if artifact.report_path.is_file():
            result.report_markdown = artifact.report_path.read_text(encoding="utf-8", errors="replace")
            result.report_path = str(artifact.report_path)
        archived_screenshots = sorted(
            str(path)
            for path in artifact.screenshots_dir.glob("*")
            if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
        )
        if archived_screenshots:
            result.screenshots = archived_screenshots
        failure_context = _failure_context_from_runner(result, run_dir=str(artifact.run_dir))
        triage = None
        if not result.success:
            triage = triage_runner_failure(
                result,
                generated_code=generated_code,
                action_dsl=action_dsl,
                approved_plan=plan_markdown,
                failure_context=failure_context,
                unknown_failure_policy=unknown_failure_policy,
            )
            triage_path = artifact.run_dir / "failure_triage.json"
            triage_path.write_text(triage.model_dump_json(indent=2) + "\n", encoding="utf-8")
            failure_context = "\n\n".join(
                [
                    failure_context,
                    "Failure triage:",
                    triage.model_dump_json(indent=2),
                ]
            )
        run_ids = [*state.run_ids, artifact.run_id]
        self._update_case(
            state,
            stage="runner_passed" if result.success else "runner_failed",
            message=result.summary or result.error or "Runner finished.",
            harness_event_data={
                "event_type": "runner_passed" if result.success else "failure_triaged",
                "failure_fingerprint": "" if result.success else _recovery_failure_fingerprint(result),
                "triage_category": triage.category if triage else "",
                "normalized_category": triage.normalized_category if triage else "TEST_IMPLEMENTATION_ERROR",
                "recovery_owner": triage.recommended_owner if triage else "runner",
                "decision": "accept_verified_pass" if result.success else (triage.recommended_action if triage else "diagnose"),
                "reason": result.summary or result.error or "Runner finished.",
                "terminal_status": "PASSED" if result.success else "",
                "internal_only": not result.success,
            },
            runner_result=result.model_dump(),
            failure_context="" if result.success else failure_context,
            report_path=result.report_path,
            screenshots=result.screenshots,
            trace_paths=result.trace_paths,
            videos=result.videos,
            generated_code=generated_code,
            generated_code_origin=generated_code_origin,
            action_dsl=action_dsl,
            plan_markdown=plan_markdown,
            immutable_manifest=immutable_manifest,
            verified_action_dsl=action_dsl if result.success else state.verified_action_dsl,
            verified_generated_code=generated_code if result.success else state.verified_generated_code,
            verified_runner_run_dir=str(artifact.run_dir) if result.success else state.verified_runner_run_dir,
            run_ids=run_ids,
        )
        if job_id:
            self._update_job(
                job_id,
                stage="runner",
                progress=self._stage_progress(job_id, 0.95),
                message="Runner finished.",
                run_id=artifact.run_id,
                artifact_refs={"runner_run_dir": str(artifact.run_dir), "report_path": result.report_path},
                harness_event_data={
                    "event_type": "runner_passed" if result.success else "failure_triaged",
                    "failure_fingerprint": "" if result.success else _recovery_failure_fingerprint(result),
                    "triage_category": triage.category if triage else "",
                    "normalized_category": triage.normalized_category if triage else "TEST_IMPLEMENTATION_ERROR",
                    "recovery_owner": triage.recommended_owner if triage else "runner",
                    "decision": "accept_verified_pass" if result.success else (triage.recommended_action if triage else "diagnose"),
                    "reason": result.summary or result.error or "Runner finished.",
                    "terminal_status": "PASSED" if result.success else "",
                    "internal_only": not result.success,
                },
            )
        return result

    def start_healer(self, request: HealerRequest) -> JobStartResponse:
        case_id = self._case_id_for_request(
            instruction=request.instruction,
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            llm_provider=request.llm_provider,
            llm_model=request.llm_model,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        return self._start_job(kind="healer", case_id=case_id, work=lambda job_id: self.run_healer(request, job_id=job_id))

    def run_healer(self, request: HealerRequest, *, job_id: str = "") -> HealerRunResult:
        case_id = self._case_id_for_request(
            instruction=request.instruction,
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        state = self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            llm_provider=request.llm_provider,
            llm_model=request.llm_model,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        instruction = request.instruction or state.requirement
        business_requirement = state.requirement or request.instruction
        initial_url = request.initial_url if request.initial_url is not None else state.initial_url
        approved_plan = request.approved_plan or state.plan_markdown
        action_dsl = request.action_dsl or state.action_dsl
        generated_code = request.generated_code or state.generated_code
        failure_context = request.failure_context or state.failure_context
        supplied_manifest = request.immutable_manifest
        stored_manifest = state.immutable_manifest
        immutable_manifest = (
            stored_manifest
            or supplied_manifest
            or build_immutable_expectation_manifest(requirement=business_requirement)
        )
        recovered_requirement = _manifest_requirement_candidate(
            immutable_manifest,
            business_requirement,
            request.instruction,
        )
        if recovered_requirement and recovered_requirement != state.requirement:
            state = self._update_case(
                state,
                stage="intent_manifest_reconciled",
                message="Runtime-only authentication context was removed before Healer validation.",
                requirement=recovered_requirement,
                harness_event_data={
                    "event_type": "intent_manifest_reconciled",
                    "decision": "preserve_frozen_business_requirement",
                    "reason": "The incoming instruction contained execution-only runtime auth context; the frozen requirement hash matched the recovered original goal.",
                    "internal_only": True,
                },
            )
            business_requirement = recovered_requirement
        if stored_manifest is not None and supplied_manifest is not None:
            stored_payload = stored_manifest.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
            supplied_payload = supplied_manifest.model_dump(
                mode="json", by_alias=True, exclude_none=True
            )
            if stored_payload != supplied_payload:
                error = (
                    "IMMUTABLE_INTENT_MANIFEST_CONFLICT: Healer request attempted "
                    "to replace the manifest already frozen for this case."
                )
                self._update_case(
                    state,
                    stage="intent_validation_rejected",
                    message="Healer rejected a replacement for the frozen intent manifest.",
                    harness_event_data={
                        "event_type": "validation_rejected",
                        "decision": "reject_manifest_replacement",
                        "reason": error,
                        "internal_only": True,
                    },
                )
                if job_id:
                    self._update_job(
                        job_id,
                        stage="healer",
                        progress=self._stage_progress(job_id, 0.95),
                        message=error,
                        level="warning",
                    )
                return HealerRunResult(
                    success=False,
                    summary="Healer was stopped before mutation because the immutable manifest changed.",
                    error=error,
                    steps=[error],
                    immutable_expectations_preserved=False,
                )
        healing_input_model: HealingInput | None = None
        failed_runner: RunnerResult | None = None
        triage = None
        if request.healing_input:
            healing_input_model = HealingInput.model_validate(request.healing_input)
        elif state.runner_result:
            try:
                failed_runner = RunnerResult.model_validate(state.runner_result)
                if not failed_runner.success:
                    triage = triage_runner_failure(
                        failed_runner,
                        generated_code=generated_code,
                        action_dsl=action_dsl,
                        approved_plan=approved_plan,
                        failure_context=failure_context,
                    )
                    healing_input_model = build_healing_input(
                        requirement=instruction,
                        planner_markdown=approved_plan,
                        action_dsl=action_dsl,
                        playwright_code=generated_code,
                        runner=failed_runner,
                        repair_history=request.repair_history or state.repair_history,
                        immutable_manifest=immutable_manifest,
                    )
            except (TypeError, ValueError):
                healing_input_model = None
        if healing_input_model is not None:
            input_manifest = healing_input_model.requirement.immutable_manifest
            if input_manifest is not None and input_manifest.model_dump(
                mode="json", by_alias=True, exclude_none=True
            ) != immutable_manifest.model_dump(
                mode="json", by_alias=True, exclude_none=True
            ):
                error = (
                    "IMMUTABLE_INTENT_MANIFEST_CONFLICT: HealingInput does not match "
                    "the case manifest frozen before recovery."
                )
                return HealerRunResult(
                    success=False,
                    summary="Healer rejected a HealingInput with a different immutable manifest.",
                    error=error,
                    steps=[error],
                    immutable_expectations_preserved=False,
                )
            target_keys = {
                item.model_dump_json(by_alias=True, exclude_none=True)
                for item in healing_input_model.requirement.explicit_targets
            }
            merged_targets = list(healing_input_model.requirement.explicit_targets)
            for target in immutable_manifest.explicit_targets:
                key = target.model_dump_json(by_alias=True, exclude_none=True)
                if key not in target_keys:
                    merged_targets.append(target)
                    target_keys.add(key)
            merged_expectations = list(
                healing_input_model.requirement.immutable_expectations
            )
            if not merged_expectations:
                merged_expectations = list(immutable_manifest.required_assertions)
            healing_input_model = healing_input_model.model_copy(
                update={
                    "requirement": healing_input_model.requirement.model_copy(
                        update={
                            "immutable_manifest": immutable_manifest,
                            "explicit_targets": merged_targets,
                            "immutable_expectations": merged_expectations,
                        }
                    )
                }
            )
            if failed_runner is None and state.runner_result:
                try:
                    failed_runner = RunnerResult.model_validate(state.runner_result)
                except (TypeError, ValueError):
                    failed_runner = None
            if triage is None and failed_runner is not None and not failed_runner.success:
                triage = triage_runner_failure(
                    failed_runner,
                    generated_code=generated_code,
                    action_dsl=action_dsl,
                    approved_plan=approved_plan,
                    failure_context=failure_context,
                )
        healing_input_payload = healing_input_dict(healing_input_model) if healing_input_model else {}
        state = self._update_case(state, stage="healer", message="Healer started.")
        if job_id:
            self._update_job(
                job_id,
                stage="healer",
                progress=self._stage_progress(job_id, 0.82),
                message="Healer is repairing generated code.",
            )
        result = _run_async(
            run_healer_agent(
                instruction=instruction,
                initial_url=initial_url,
                llm_provider=request.llm_provider,
                llm_model=request.llm_model,
                approved_plan=approved_plan,
                action_dsl=action_dsl,
                generated_code=generated_code,
                failure_context=failure_context,
                healing_input=healing_input_payload or None,
                allow_full_spec_regeneration=(
                    request.allow_full_spec_regeneration
                    if request.allow_full_spec_regeneration is not None
                    else not bool(request.platform_case_id or state.platform_case_id)
                ),
            ),
            cancel_event=self._cancel_event_for(job_id),
        )
        self._raise_if_cancelled(job_id)
        candidate_gate_error = _healer_candidate_gate_error(
            result,
            immutable_manifest=immutable_manifest,
            requirement=business_requirement,
            action_dsl=action_dsl,
            approved_plan=approved_plan,
        )
        if candidate_gate_error:
            preserved = (
                result.immutable_expectations_preserved
                and not candidate_gate_error.startswith("IMMUTABLE_INTENT_VALIDATION_REJECTED:")
            )
            result = result.model_copy(
                update={
                    "success": False,
                    "summary": "Healer candidate was rejected by the final execution gate.",
                    "error": candidate_gate_error,
                    "steps": [*result.steps, candidate_gate_error],
                    "healed_code": "",
                    "healed_action_dsl": "",
                    "immutable_expectations_preserved": preserved,
                }
            )
            if job_id:
                self._update_job(
                    job_id,
                    stage="healer",
                    progress=self._stage_progress(job_id, 0.9),
                    message=candidate_gate_error,
                    level="warning",
                    harness_event_data={
                        "event_type": "validation_rejected",
                        "decision": "reject_healer_candidate_before_delivery",
                        "reason": candidate_gate_error,
                        "patch_scope": result.patch_scope,
                        "internal_only": True,
                    },
                )
        artifact = save_run_artifact(
            stage="healer",
            result=result,
            initial_url=initial_url or "",
            instruction=instruction,
            llm_provider=request.llm_provider or "",
            llm_model=request.llm_model or "",
            case_id=case_id,
            plan_markdown=approved_plan,
            generated_code=generated_code,
            failure_context=failure_context,
            extra={
                "healed_code_available": bool(result.healed_code),
                "healed_action_dsl_available": bool(result.healed_action_dsl),
                "repair_layer": result.repair_layer,
                "failure_fingerprint": result.failure_fingerprint,
                "patch_fingerprint": result.patch_fingerprint,
                "patch_count": len(result.patches),
                "patch_scope": result.patch_scope,
                "before_code_hash": result.before_code_hash,
                "after_code_hash": result.after_code_hash,
                "immutable_expectations_preserved": result.immutable_expectations_preserved,
            },
        )
        if healing_input_model:
            healing_input_path = artifact.run_dir / "healing-input.json"
            healing_input_path.write_text(
                healing_input_model.model_dump_json(by_alias=True, exclude_none=True, indent=2) + "\n",
                encoding="utf-8",
            )
        else:
            healing_input_path = None
        repair_history_path = artifact.run_dir / "repair-history.json"
        repair_history_path.write_text(
            json.dumps(
                request.repair_history or state.repair_history,
                ensure_ascii=False,
                indent=2,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )
        if result.patches:
            (artifact.run_dir / "healing-patches.json").write_text(
                json.dumps(patch_dicts(result.patches), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        if result.healed_code:
            (artifact.run_dir / "healed.spec.ts").write_text(result.healed_code.strip() + "\n", encoding="utf-8")
        if result.healed_action_dsl:
            (artifact.run_dir / "healed-action-dsl.json").write_text(
                result.healed_action_dsl.strip() + "\n",
                encoding="utf-8",
            )
        run_ids = [*state.run_ids, artifact.run_id]
        self._update_case(
            state,
            stage="healed" if result.success else "healer_failed",
            message=result.summary or result.error or "Healer finished.",
            harness_event_data={
                "event_type": "repair_candidate_created" if result.success else "repair_candidate_rejected",
                "attempt_number": len(request.repair_history or state.repair_history) + 1,
                "failure_fingerprint": result.failure_fingerprint,
                "triage_category": triage.category if triage else "unknown",
                "normalized_category": triage.normalized_category if triage else "UNKNOWN",
                "recovery_owner": "healer",
                "decision": "rerun_candidate" if result.success else "reject_candidate",
                "reason": result.summary or result.error or "Healer finished.",
                "patch_scope": result.patch_scope,
                "before_code_hash": result.before_code_hash,
                "after_code_hash": result.after_code_hash,
                "internal_only": True,
            },
            healer_result=result.model_dump(),
            healed_code=result.healed_code or state.healed_code,
            action_dsl=result.healed_action_dsl or state.action_dsl,
            immutable_expectations=(
                [
                    item.model_dump(mode="json", by_alias=True, exclude_none=True)
                    for item in healing_input_model.requirement.immutable_expectations
                ]
                if healing_input_model
                else state.immutable_expectations
            ),
            immutable_manifest=immutable_manifest,
            repair_history=request.repair_history or state.repair_history,
            healing_input_path=str(healing_input_path or state.healing_input_path),
            repair_history_path=str(repair_history_path),
            run_ids=run_ids,
        )
        if job_id:
            context_refs = _context_budget_artifact_refs("healer", result, case_id=case_id)
            self._update_job(
                job_id,
                stage="healer",
                progress=self._stage_progress(job_id, 0.9),
                message="Healer finished." + _context_budget_message_suffix(context_refs),
                run_id=artifact.run_id,
                artifact_refs={"healer_run_dir": str(artifact.run_dir), **context_refs},
            )
        return result

    def start_suite_run(self, request: SuiteRunRequest) -> JobStartResponse:
        return self._start_job(
            kind="suite_runner",
            suite_id=request.suite_id,
            work=lambda job_id: self._run_suite_job(request, job_id=job_id),
        )

    def _run_suite_job(self, request: SuiteRunRequest, *, job_id: str) -> dict[str, Any]:
        suite = load_suite_by_id(request.suite_id)
        if not suite:
            raise ValueError(f"Suite not found: {request.suite_id}")

        run_results: list[dict[str, Any]] = []
        candidates = self._suite_run_candidates(suite)
        if not candidates:
            raise ValueError("Suite has no generated route or case code to run.")
        if request.pipeline_mode and all(str(candidate.get("action_dsl") or "").strip() for candidate in candidates):
            pipeline_instruction = _instruction_with_runtime_auth_context(suite.source_requirement)
            pipeline_action_dsl = _compose_action_dsl_sequence(
                [(str(candidate["id"]), str(candidate.get("action_dsl") or "")) for candidate in candidates]
            )
            pipeline_code = _render_action_dsl_code(
                action_dsl=pipeline_action_dsl,
                instruction=pipeline_instruction,
                initial_url=request.initial_url or suite.initial_url,
            )
            self._update_job(
                job_id,
                stage="suite_runner",
                progress=0.72,
                message=f"Running suite pipeline with {len(candidates)} item(s) in one Playwright execution.",
                suite_id=request.suite_id,
                artifact_refs={"execution_mode": "suite_pipeline"},
            )
            result = self.run_runner(
                RunnerRequest(
                    case_id=f"{suite.suite_id}-pipeline",
                    instruction=pipeline_instruction,
                    initial_url=request.initial_url or suite.initial_url,
                    generated_code=pipeline_code,
                    plan_markdown="\n\n".join(str(candidate.get("plan_markdown") or "") for candidate in candidates).strip(),
                    action_dsl=pipeline_action_dsl,
                    llm_provider=request.llm_provider or suite.llm_provider,
                    llm_model=request.llm_model or suite.llm_model,
                    browser_headless=request.browser_headless,
                    save_passed_case=False,
                    resolve_route_assets=False,
                ),
                job_id=job_id,
            )
            run_results = [
                {"id": candidate["id"], "success": result.success, "summary": result.summary, "execution_mode": "suite_pipeline"}
                for candidate in candidates
            ]
            return {
                "suite_id": request.suite_id,
                "execution_mode": "suite_pipeline",
                "success": result.success,
                "items": run_results,
                "report_path": result.report_path,
            }
        for index, candidate in enumerate(candidates, start=1):
            candidate_instruction = _instruction_with_runtime_auth_context(str(candidate["instruction"]))
            self._update_job(
                job_id,
                stage="suite_runner",
                progress=0.05 + (index - 1) / max(1, len(candidates)) * 0.85,
                message=f"Running suite item {index}/{len(candidates)}: {candidate['id']}",
            )
            result = self.run_runner(
                RunnerRequest(
                    case_id=candidate["case_id"],
                    instruction=candidate_instruction,
                    initial_url=request.initial_url or suite.initial_url,
                    generated_code=candidate["generated_code"],
                    plan_markdown=candidate.get("plan_markdown", ""),
                    action_dsl=candidate.get("action_dsl", ""),
                    llm_provider=request.llm_provider or suite.llm_provider,
                    llm_model=request.llm_model or suite.llm_model,
                    browser_headless=request.browser_headless,
                    save_passed_case=False,
                )
            )
            run_results.append({"id": candidate["id"], "success": result.success, "summary": result.summary})
            if request.stop_on_failure and not result.success:
                break
        return {"suite_id": request.suite_id, "items": run_results}

    def _suite_run_candidates(self, suite: TestSuiteDraft) -> list[dict[str, str]]:
        candidates: list[dict[str, str]] = []
        for route in suite.route_fragments:
            generated_code = route.generated_code.strip()
            plan_markdown = route.plan_markdown
            action_dsl = route.action_dsl
            if not generated_code or self._route_asset_code_needs_refresh(generated_code):
                route_asset_ids = route_asset_ids_for_route(suite, route.route_id)
                if route_asset_ids:
                    plan_markdown = plan_markdown or compose_asset_plan_markdown(route_asset_ids)
                    action_dsl = action_dsl or compose_asset_action_dsl(route_asset_ids)
                    generated_code, _ = self._route_asset_generated_code(
                        route_asset_ids,
                        instruction=route.instruction,
                        initial_url=suite.initial_url,
                    )
            if generated_code:
                candidates.append(
                    {
                        "id": route.route_id,
                        "case_id": f"{suite.suite_id}-{route.route_id}",
                        "instruction": route.instruction,
                        "generated_code": generated_code,
                        "plan_markdown": plan_markdown,
                        "action_dsl": action_dsl,
                    }
                )
        for draft in suite.drafts:
            if draft.status == ROUTE_COVERED_STATUS:
                continue
            draft_case_id = self._case_id_for_request(
                instruction=draft.instruction,
                initial_url=suite.initial_url,
                platform_suite_id=suite.suite_id,
                platform_case_id=draft.draft_id,
            )
            state = load_case_state(draft_case_id)
            generated_code = state.generated_code.strip() if state else ""
            plan_markdown = state.plan_markdown if state else ""
            action_dsl = state.action_dsl if state else ""
            if not generated_code or self._route_asset_code_needs_refresh(generated_code):
                route_asset_ids = route_asset_ids_for_draft(suite, draft)
                if route_asset_ids:
                    plan_markdown = plan_markdown or compose_asset_plan_markdown(route_asset_ids)
                    action_dsl = action_dsl or compose_asset_action_dsl(route_asset_ids)
                    generated_code, _ = self._route_asset_generated_code(
                        route_asset_ids,
                        instruction=draft.instruction,
                        initial_url=suite.initial_url,
                    )
            if generated_code:
                candidates.append(
                    {
                        "id": draft.draft_id,
                        "case_id": draft_case_id,
                        "instruction": draft.instruction,
                        "generated_code": generated_code,
                        "plan_markdown": plan_markdown,
                        "action_dsl": action_dsl,
                    }
                )
        return candidates

    def _select_route_asset_flow(
        self,
        *,
        instruction: str,
        initial_url: str | None,
        auth_instruction: str = "",
        goal_instruction: str = "",
        route_asset_ids: list[str] | None = None,
        match_limit: int = 5,
        direct_reuse_min_score: float = 0.68,
        direct_for_provided_assets: bool = False,
        provided_asset_target_text: str = "",
        excluded_asset_ids: set[str] | None = None,
        allow_same_origin: bool = False,
        require_explicit_auth: bool = False,
        allow_unhealthy: bool = False,
        allow_incompatible_auth_tail: bool = False,
    ) -> dict[str, Any]:
        if not AGENT_ROUTE_ASSET_REUSE_ENABLED:
            return {}
        candidates: list[dict[str, Any]] = []
        auth_context = auth_instruction or instruction
        immutable_goal = goal_instruction.strip() or instruction
        excluded = set(excluded_asset_ids or set())
        if route_asset_ids:
            provided_ids = [asset_id for asset_id in route_asset_ids if asset_id not in excluded]
            if provided_ids:
                candidates.append(
                    {
                        "source": "provided_assets",
                        "asset_ids": provided_ids,
                        "match_score": 1.0,
                        "match_reason": "Provided by Architect suite item or case state.",
                    }
                )
        else:
            for match in match_route_asset_records(
                initial_url,
                instruction,
                limit=max(1, match_limit),
                auth_instruction=auth_context,
                excluded_asset_ids=sorted(excluded),
                allow_same_origin=allow_same_origin,
                include_unhealthy=allow_unhealthy,
                ignore_auth_conflict=allow_incompatible_auth_tail,
                intent_instruction=immutable_goal,
            ):
                candidates.append(
                    {
                        "source": "matched_assets",
                        "asset_ids": [match.asset.asset_id],
                        "match_score": match.score,
                        "match_reason": match.reason,
                    }
                )

        best: dict[str, Any] = {}
        for candidate in candidates:
            candidate_asset_ids = list(candidate["asset_ids"])
            assets = expand_route_asset_chain(candidate_asset_ids)
            if not assets:
                continue
            if any(asset.asset_id in excluded for asset in assets):
                continue
            health_issue = route_asset_chain_health_issue(assets)
            if health_issue and not allow_unhealthy:
                continue
            url_conflict = route_asset_chain_url_conflict(
                assets,
                initial_url,
                allow_same_origin=allow_same_origin,
            )
            if url_conflict:
                continue
            intent_conflict = route_asset_chain_intent_conflict(assets, immutable_goal)
            if intent_conflict:
                continue
            if (
                require_explicit_auth
                and any(route_asset_auth_strategies(asset) for asset in assets)
                and not instruction_auth_strategies(auth_context)
            ):
                continue
            auth_conflict = route_asset_chain_auth_conflict(assets, auth_context)
            if auth_conflict and not allow_incompatible_auth_tail:
                continue
            expanded_ids = [asset.asset_id for asset in assets]
            setup_action_dsl = compose_asset_action_dsl(candidate_asset_ids)
            plan_markdown = compose_asset_plan_markdown(candidate_asset_ids)
            prepared_context = compose_asset_context_markdown(candidate_asset_ids)
            auth_tail_adapted = False
            if auth_conflict:
                setup_action_dsl = _auth_neutral_route_tail(setup_action_dsl)
                if not setup_action_dsl:
                    continue
                auth_tail_adapted = True
                warnings = [
                    "Stored route authentication was incompatible with the current runtime strategy; "
                    "only the same-origin post-login navigation tail was retained."
                ]
                prepared_context = (
                    "Planner-confirmed, same-origin, read-only navigation tail. The Agent removed the stored "
                    "authentication prefix because the current platform account uses a different auth strategy. "
                    "Execute the supplied setup Action DSL only after the current runtime login."
                )
                generated_code = _render_action_dsl_code(
                    action_dsl=setup_action_dsl,
                    instruction=instruction or "reused same-origin route tail",
                    initial_url=initial_url,
                )
            else:
                generated_code, warnings = self._route_asset_generated_code(
                    candidate_asset_ids,
                    instruction=instruction or "reused route asset flow",
                    initial_url=initial_url,
                )
            coverage_score = _asset_instruction_coverage_score(assets, immutable_goal)
            endpoint_coverage_score = _asset_endpoint_coverage_score(assets, provided_asset_target_text)
            has_action_dsl = bool(setup_action_dsl.strip())
            has_generated_code = bool(generated_code.strip())
            provided_assets = candidate["source"] == "provided_assets"
            provided_assets_cover_target = (
                provided_assets
                and direct_for_provided_assets
                and endpoint_coverage_score >= 0.38
            )
            can_run_direct = has_action_dsl and has_generated_code and (
                provided_assets_cover_target or coverage_score >= direct_reuse_min_score
            )
            flow = {
                "source": candidate["source"],
                "asset_ids": candidate_asset_ids,
                "expanded_asset_ids": expanded_ids,
                "assets": assets,
                "prepared_context": prepared_context,
                "plan_markdown": plan_markdown,
                "setup_action_dsl": setup_action_dsl,
                "generated_code": generated_code,
                "coverage_score": coverage_score,
                "endpoint_coverage_score": endpoint_coverage_score,
                "match_score": candidate.get("match_score", 0.0),
                "match_reason": candidate.get("match_reason", ""),
                "warnings": warnings,
                "auth_tail_adapted": auth_tail_adapted,
                "step_count": _action_dsl_step_count(setup_action_dsl),
                "has_action_dsl": has_action_dsl,
                "has_generated_code": has_generated_code,
                "direct_reuse_reason": (
                    "provided_assets_cover_route_endpoint"
                    if provided_assets_cover_target and has_action_dsl and has_generated_code
                    else "coverage_score_met"
                    if can_run_direct
                    else "missing_artifacts_or_low_coverage"
                ),
                "can_run_direct": can_run_direct,
            }
            if not best:
                best = flow
                continue
            best_key = (
                1 if best.get("can_run_direct") else 0,
                float(best.get("coverage_score") or 0.0),
                float(best.get("match_score") or 0.0),
                int(best.get("step_count") or 0),
            )
            flow_key = (
                1 if flow.get("can_run_direct") else 0,
                float(flow.get("coverage_score") or 0.0),
                float(flow.get("match_score") or 0.0),
                int(flow.get("step_count") or 0),
            )
            if flow_key > best_key:
                best = flow
        return best

    def _full_agent_case_id(
        self,
        *,
        request: FullAgentRunRequest,
        instruction: str,
        suite_id: str = "",
        item_id: str = "",
        fallback_case_id: str = "",
    ) -> str:
        if request.platform_ephemeral and item_id:
            digest = hashlib.sha256(
                json.dumps(
                    {
                        "suite_id": suite_id,
                        "item_id": item_id,
                        "instruction": instruction,
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ).encode("utf-8")
            ).hexdigest()[:12]
            base_case_id = request.case_id or fallback_case_id or "platform-case"
            return self._case_id_for_request(
                instruction=instruction,
                initial_url=request.initial_url,
                case_id=f"{base_case_id}-{digest}",
            )
        platform_case_id = item_id or request.platform_case_id
        return self._case_id_for_request(
            instruction=instruction,
            initial_url=request.initial_url,
            case_id=fallback_case_id if not item_id else "",
            platform_project_id=request.platform_project_id,
            platform_suite_id=suite_id or request.platform_suite_id,
            platform_case_id=platform_case_id,
        )

    def _full_agent_runnable_items(
        self,
        suite: TestSuiteDraft,
        *,
        request: FullAgentRunRequest,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        fallback_order = 0
        for route in suite.route_fragments:
            fallback_order += 1
            items.append(
                {
                    "kind": "route",
                    "item_id": route.route_id,
                    "title": route.title,
                    "instruction": route.instruction,
                    "execution_order": route.execution_order or fallback_order,
                    "_fallback_order": fallback_order,
                    "route_asset_ids": route_asset_ids_for_route(suite, route.route_id),
                    "risk_level": "readonly",
                    "automatable": True,
                }
            )
        for draft in suite.drafts:
            fallback_order += 1
            if draft.status == ROUTE_COVERED_STATUS:
                continue
            if not draft.automatable or draft.risk_level == "blocked":
                continue
            if draft.risk_level != "readonly" and not request.max_permission_mode:
                continue
            items.append(
                {
                    "kind": "draft",
                    "item_id": draft.draft_id,
                    "title": draft.title,
                    "instruction": draft.instruction,
                    "execution_order": draft.execution_order or fallback_order,
                    "_fallback_order": fallback_order,
                    "route_asset_ids": route_asset_ids_for_draft(suite, draft),
                    "risk_level": draft.risk_level,
                    "automatable": draft.automatable,
                }
            )
        limit = max(1, int(request.max_auto_items or 1))
        items.sort(key=lambda item: (int(item.get("execution_order") or 0), int(item.get("_fallback_order") or 0)))
        return items[:limit]

    def _apply_route_asset_flow_to_case(
        self,
        *,
        case_id: str,
        instruction: str,
        initial_url: str | None,
        request: FullAgentRunRequest,
        flow: dict[str, Any],
        suite_id: str = "",
        suite_item_id: str = "",
    ) -> CaseState:
        state = self._ensure_case_state(
            case_id=case_id,
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=request.llm_provider,
            llm_model=request.llm_model,
            platform_project_id=request.platform_project_id,
            platform_suite_id=suite_id or request.platform_suite_id,
            platform_case_id=suite_item_id or request.platform_case_id,
        )
        asset_ids = list(flow.get("asset_ids") or [])
        if asset_ids:
            mark_route_assets_used(asset_ids)
        return self._update_case(
            state,
            stage="route_assets",
            message=(
                "全自动 Agent 已加载全局节点产物，"
                f"覆盖评分={float(flow.get('coverage_score') or 0.0):.2f}。"
            ),
            route_asset_ids=asset_ids,
            plan_markdown=state.plan_markdown or str(flow.get("plan_markdown") or ""),
            action_dsl=state.action_dsl or str(flow.get("setup_action_dsl") or ""),
            generated_code=(
                str(flow.get("generated_code") or "")
                if self._route_asset_code_needs_refresh(state.generated_code)
                else state.generated_code or str(flow.get("generated_code") or "")
            ),
            **self._suite_item_state_updates(suite_id=suite_id, item_id=suite_item_id),
        )

    def _run_full_agent_runner_with_legacy_nested_recovery(
        self,
        *,
        request: FullAgentRunRequest,
        job_id: str,
        case_id: str,
        instruction: str,
        generated_code: str,
        plan_markdown: str,
        action_dsl: str,
        suite_id: str = "",
        suite_item_id: str = "",
        setup_action_dsl: str = "",
        setup_context: str = "",
    ) -> dict[str, Any]:
        final_generated_code = generated_code
        final_action_dsl = action_dsl
        final_plan_markdown = plan_markdown
        final_code_origin = "action_dsl"
        effective_instruction = _instruction_with_runtime_auth_context(instruction)
        initial_state = self._ensure_case_state(
            case_id=case_id,
            instruction=instruction,
            initial_url=request.initial_url,
            platform_project_id=request.platform_project_id,
            platform_suite_id=suite_id or request.platform_suite_id,
            platform_case_id=suite_item_id or request.platform_case_id,
        )
        immutable_manifest = (
            initial_state.immutable_manifest
            or build_immutable_expectation_manifest(
                requirement=instruction,
                generation_context=request.generation_context,
            )
        )
        if initial_state.immutable_manifest is None:
            self._update_case(
                initial_state,
                stage="intent_manifest_frozen",
                message="Harness froze the original case goal before recovery began.",
                immutable_manifest=immutable_manifest,
                harness_event_data={
                    "event_type": "intent_manifest_frozen",
                    "decision": "freeze_original_business_intent",
                    "reason": "Planner, Generator, and Healer candidates must preserve one shared manifest.",
                    "internal_only": True,
                },
            )
        unknown_failure_policy = request.unknown_failure_policy or (
            "stop"
            if request.platform_ephemeral or request.platform_case_id
            else "single_diagnostic_heal"
        )
        allow_full_spec_regeneration = (
            request.allow_full_spec_regeneration
            if request.allow_full_spec_regeneration is not None
            else not bool(request.platform_ephemeral or request.platform_case_id)
        )

        def run_recovery_runner(*, code: str, dsl: str, origin: str = "generator") -> RunnerResult:
            nonlocal final_generated_code, final_action_dsl, final_plan_markdown, final_code_origin
            self._update_job(
                job_id,
                stage="generator",
                progress=0.78,
                message="FINAL_DSL_VALIDATION_STARTED",
                case_id=case_id,
                suite_id=suite_id,
            )
            try:
                plan_for_gate = parse_action_plan_json(dsl)
                dsl_issues = validate_final_action_plan(plan_for_gate)
            except ValueError as exc:
                dsl_issues = [str(exc)]
            if dsl_issues:
                message = "FINAL_DSL_VALIDATION_REJECTED: " + " ".join(dsl_issues)
                self._update_job(
                    job_id,
                    stage="healer",
                    progress=0.8,
                    message=message,
                    level="warning",
                    case_id=case_id,
                    suite_id=suite_id,
                )
                return RunnerResult(
                    success=False,
                    summary="测试未启动：最终 DSL Producer 合同校验未通过。",
                    error=message,
                    steps=[message],
                )
            self._update_job(
                job_id,
                stage="generator",
                progress=0.79,
                message="FINAL_DSL_VALIDATION_PASSED",
                case_id=case_id,
                suite_id=suite_id,
            )
            result = self.run_runner(
                RunnerRequest(
                    instruction=effective_instruction,
                    initial_url=request.initial_url,
                    generated_code=code,
                    generated_code_origin=origin,
                    case_id=case_id,
                    platform_project_id=request.platform_project_id,
                    platform_suite_id=suite_id or request.platform_suite_id,
                    platform_case_id=suite_item_id or request.platform_case_id,
                    browser_headless=request.browser_headless,
                    plan_markdown=plan_markdown,
                    action_dsl=dsl,
                    llm_provider=request.llm_provider or "",
                    llm_model=request.llm_model or "",
                    immutable_manifest=immutable_manifest,
                    unknown_failure_policy=unknown_failure_policy,
                ),
                job_id=job_id,
            )
            if "FINAL_TS_VALIDATION_REJECTED" in (result.error or ""):
                self._update_job(
                    job_id,
                    stage="healer",
                    progress=0.8,
                    message="FINAL_TS_VALIDATION_REJECTED",
                    level="warning",
                    case_id=case_id,
                    suite_id=suite_id,
                )
            # Runner may normalize a generated candidate from Action DSL. Read
            # CaseState after each attempt so this bundle identifies the exact
            # source that produced its final RunnerResult.
            executed_state = self.get_case_state(case_id)
            final_generated_code = executed_state.generated_code or code
            final_action_dsl = executed_state.action_dsl or dsl
            final_plan_markdown = executed_state.plan_markdown or plan_markdown
            final_code_origin = executed_state.generated_code_origin or origin
            return result

        runner = run_recovery_runner(
            code=generated_code,
            dsl=action_dsl,
            origin="action_dsl",
        )
        healer: HealerRunResult | None = None
        rerun: RunnerResult | None = None
        triage = None
        healer_attempted = False
        healer_skip_reason = ""
        generator_retry: GeneratedTestResult | None = None
        generator_retry_attempted = False
        generator_retry_summary = ""
        generator_retry_error = ""
        planner_retry: PlannerRunResult | None = None
        planner_retry_attempted = False
        planner_retry_summary = ""
        planner_retry_error = ""
        recovery_attempts: list[dict[str, Any]] = []
        recovery_stop_reason = ""
        persisted_state = self.get_case_state(case_id)
        repair_history: list[RepairAttempt] = []
        for item in persisted_state.repair_history:
            try:
                repair_history.append(RepairAttempt.model_validate(item))
            except (TypeError, ValueError):
                continue
        latest_healing_input: HealingInput | None = None
        baseline_healing_requirement = None
        healing_started = False
        current_healer_attempts = 0

        def repair_history_payload() -> list[dict[str, Any]]:
            return [
                item.model_dump(mode="json", by_alias=True, exclude_none=True)
                for item in repair_history
            ]

        def prepare_healing_input(
            *,
            failed_runner: RunnerResult,
            current_plan: str,
            current_dsl: str,
            current_code: str,
            live_reexploration_plan: str = "",
            baseline_requirement: Any = None,
        ) -> HealingInput:
            prepared = build_healing_input(
                requirement=instruction,
                planner_markdown=current_plan,
                action_dsl=current_dsl,
                playwright_code=current_code,
                runner=failed_runner,
                repair_history=repair_history,
                live_reexploration_plan=live_reexploration_plan,
                baseline_requirement=baseline_requirement,
                immutable_manifest=immutable_manifest,
            )
            return prepared

        def persist_healing_progress(
            healing_input: HealingInput,
            failed_runner: RunnerResult,
            *,
            message: str,
        ) -> HealingInput:
            persisted_input = healing_input.model_copy(update={"repair_history": list(repair_history)})
            input_path = ""
            history_path = ""
            report_path = Path(failed_runner.report_path) if failed_runner.report_path else None
            try:
                if report_path is not None and report_path.parent.is_dir():
                    input_file = report_path.parent / "healing-input.json"
                    history_file = report_path.parent / "repair-history.json"
                    input_file.write_text(
                        persisted_input.model_dump_json(by_alias=True, exclude_none=True, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    history_file.write_text(
                        json.dumps(repair_history_payload(), ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    input_path = str(input_file)
                    history_path = str(history_file)
            except OSError as exc:
                self._update_job(
                    job_id,
                    stage="healer",
                    message=f"Healing artifact persistence warning: {type(exc).__name__}: {exc}",
                    level="warning",
                    case_id=case_id,
                    suite_id=suite_id,
                )
            current_state = self.get_case_state(case_id)
            self._update_case(
                current_state,
                stage="healing_progress",
                message=message,
                harness_event_data={
                    "event_type": "healing_evidence_persisted",
                    "attempt_number": len(repair_history),
                    "failure_fingerprint": persisted_input.failure.fingerprint,
                    "triage_category": triage.category if triage else "unknown",
                    "normalized_category": triage.normalized_category if triage else "UNKNOWN",
                    "recovery_owner": triage.recommended_owner if triage else "healer",
                    "decision": triage.recommended_action if triage else "prepare_healer",
                    "reason": message,
                    "artifact_references": {
                        "healingInputPath": input_path,
                        "repairHistoryPath": history_path,
                    },
                    "internal_only": True,
                },
                immutable_expectations=[
                    item.model_dump(mode="json", by_alias=True, exclude_none=True)
                    for item in persisted_input.requirement.immutable_expectations
                ],
                immutable_manifest=immutable_manifest,
                repair_history=repair_history_payload(),
                healing_input_path=input_path or current_state.healing_input_path,
                repair_history_path=history_path or current_state.repair_history_path,
            )
            return persisted_input

        if request.auto_heal and not runner.success:
            failure_context = _failure_context_from_runner(runner)
            triage = triage_runner_failure(
                runner,
                generated_code=generated_code,
                action_dsl=action_dsl,
                approved_plan=plan_markdown,
                failure_context=failure_context,
                unknown_failure_policy=unknown_failure_policy,
            )
            initial_recovery_attempt = {
                "cycle": 1,
                "failure_fingerprint": _recovery_failure_fingerprint(runner),
                "triage_category": triage.category,
                "recommended_action": triage.recommended_action,
                "runner_success": False,
            }
            recovery_attempts.append(initial_recovery_attempt)
            active_generated_code = generated_code
            active_action_dsl = action_dsl
            latest_healing_input = prepare_healing_input(
                failed_runner=runner,
                current_plan=plan_markdown,
                current_dsl=active_action_dsl,
                current_code=active_generated_code,
            )
            baseline_healing_requirement = latest_healing_input.requirement
            latest_healing_input = persist_healing_progress(
                latest_healing_input,
                runner,
                message="Runner failure was captured as the immutable P0-Final HealingInput.",
            )
            healing_started = True
            self._update_job(
                job_id,
                stage="healer",
                progress=0.83,
                message=(
                    "Healer received the structured Runner failure package and activePage evidence; "
                    "it will apply a bounded patch or request controlled live re-exploration."
                ),
                case_id=case_id,
                suite_id=suite_id,
                artifact_refs={
                    "healing_failure_fingerprint": latest_healing_input.failure.fingerprint,
                    "healing_failed_step_index": latest_healing_input.planner_context.failed_step_index,
                },
                harness_event_data={
                    "event_type": "failure_triaged",
                    "attempt_number": 1,
                    "failure_fingerprint": latest_healing_input.failure.fingerprint,
                    "triage_category": triage.category,
                    "normalized_category": triage.normalized_category,
                    "recovery_owner": triage.recommended_owner,
                    "decision": triage.recommended_action,
                    "reason": triage.summary,
                    "internal_only": True,
                },
            )
            seen_code_fingerprints = {_recovery_code_fingerprint(generated_code)}
            seen_behavior_fingerprints = {recovery_behavior_fingerprint(generated_code)}
            if triage.should_rerun_planner:
                planner_retry_attempted = True
                self._update_job(
                    job_id,
                    stage="planner",
                    progress=0.84,
                    message=(
                        "Auto recovery is rerunning Planner Explorer because Runner triage "
                        f"recommended {triage.recommended_action}."
                    ),
                    case_id=case_id,
                    suite_id=suite_id,
                    artifact_refs={"auto_recovery_action": triage.recommended_action},
                    harness_event_data={
                        "event_type": "recovery_routed",
                        "attempt_number": 1,
                        "failure_fingerprint": latest_healing_input.failure.fingerprint,
                        "triage_category": triage.category,
                        "normalized_category": triage.normalized_category,
                        "recovery_owner": "planner",
                        "decision": "rerun_planner",
                        "reason": triage.summary,
                        "internal_only": True,
                    },
                )
                planner_retry = self.run_planner(
                    PlannerRequest(
                        instruction=effective_instruction,
                        initial_url=request.initial_url,
                        llm_provider=request.llm_provider,
                        llm_model=request.llm_model,
                        case_id=case_id,
                        suite_id=suite_id,
                        suite_item_id=suite_item_id,
                        platform_project_id=request.platform_project_id,
                        platform_suite_id=suite_id or request.platform_suite_id,
                        platform_case_id=suite_item_id or request.platform_case_id,
                        existing_plan=plan_markdown,
                        revision_feedback=(
                            f"Runner triage recommended {triage.recommended_action} "
                            f"for category {triage.category}. Re-plan from the live page evidence.\n\n"
                            f"{failure_context}"
                        ),
                        browser_headless=request.browser_headless,
                        explorer_enabled=True,
                        prepared_case_context=setup_context,
                        setup_action_dsl=setup_action_dsl,
                        resolve_route_assets=False,
                        allow_recovery_without_assets=True,
                        allow_setup_failure_reexplore=True,
                        allow_planner_recovery_fallback=request.allow_planner_recovery_fallback,
                        max_permission_mode=request.max_permission_mode,
                        allow_security_challenges=request.allow_security_challenges,
                    ),
                    job_id=job_id,
                )
                planner_retry_summary = _planner_retry_summary(planner_retry)
                planner_retry_error = planner_retry.error or ""
                initial_recovery_attempt["planner_summary"] = planner_retry_summary
                initial_recovery_attempt["planner_success"] = bool(planner_retry.plan_markdown)
                if planner_retry.plan_markdown:
                    plan_markdown = planner_retry.plan_markdown
                else:
                    self._update_job(
                        job_id,
                        stage="planner",
                        progress=0.86,
                        message=planner_retry_error or planner_retry_summary or "Planner auto recovery did not produce a plan.",
                        level="warning",
                        case_id=case_id,
                        suite_id=suite_id,
                    )
            should_retry_generator = triage.should_rerun_generator and (
                not triage.should_rerun_planner or bool(planner_retry and planner_retry.plan_markdown)
            )
            if should_retry_generator:
                generator_retry_attempted = True
                self._update_job(
                    job_id,
                    stage="generator",
                    progress=0.86,
                    message=(
                        "Auto recovery is rerunning Generator with live verification because Runner triage "
                        f"recommended {triage.recommended_action}."
                    ),
                    case_id=case_id,
                    suite_id=suite_id,
                    artifact_refs={"auto_recovery_action": triage.recommended_action},
                )
                generator_retry = self.run_generator(
                    GeneratorRequest(
                        instruction=effective_instruction,
                        initial_url=request.initial_url,
                        llm_provider=request.llm_provider,
                        llm_model=request.llm_model,
                        case_id=case_id,
                        suite_id=suite_id,
                        suite_item_id=suite_item_id,
                        platform_project_id=request.platform_project_id,
                        platform_suite_id=suite_id or request.platform_suite_id,
                        platform_case_id=suite_item_id or request.platform_case_id,
                        platform_scenario_id=request.platform_scenario_id,
                        platform_writeback_case_id=request.platform_writeback_case_id,
                        platform_writeback_enabled=request.platform_writeback_enabled,
                        approved_plan=_generator_recovery_plan(plan_markdown, triage.category, failure_context),
                        verify_with_runner=False,
                        browser_headless=request.browser_headless,
                        setup_action_dsl=setup_action_dsl,
                        setup_context=setup_context,
                        resolve_route_assets=False,
                    ),
                    job_id=job_id,
                )
                generator_retry_summary = generator_retry.summary
                generator_retry_error = generator_retry.error or ""
                initial_recovery_attempt["generator_summary"] = generator_retry_summary
                initial_recovery_attempt["generator_success"] = bool(generator_retry.code)
                if generator_retry.code:
                    if _recovery_code_fingerprint(generator_retry.code) == _recovery_code_fingerprint(generated_code):
                        generator_retry_error = "Generator produced the same code version that already failed Runner."
                        recovery_stop_reason = generator_retry_error
                        initial_recovery_attempt["stop_reason"] = recovery_stop_reason
                    else:
                        candidate_behavior = recovery_behavior_fingerprint(generator_retry.code)
                        if (
                            recovery_requires_interaction_progress(triage.category)
                            and candidate_behavior in seen_behavior_fingerprints
                        ):
                            generator_retry_error = (
                                "Generator changed code text but did not change the executable interaction path required by Runner evidence."
                            )
                            recovery_stop_reason = generator_retry_error
                            initial_recovery_attempt["stop_reason"] = recovery_stop_reason
                        else:
                            seen_code_fingerprints.add(_recovery_code_fingerprint(generator_retry.code))
                            seen_behavior_fingerprints.add(candidate_behavior)
                            active_generated_code = generator_retry.code
                            active_action_dsl = generator_retry.action_dsl or active_action_dsl
                            rerun = run_recovery_runner(code=active_generated_code, dsl=active_action_dsl, origin="generator")
                            initial_recovery_attempt["runner_success"] = rerun.success
                        if rerun is not None and not rerun.success:
                            failure_context = _failure_context_from_runner(rerun)
                            triage = triage_runner_failure(
                                rerun,
                                generated_code=active_generated_code,
                                action_dsl=active_action_dsl,
                                approved_plan=plan_markdown,
                                failure_context=failure_context,
                                unknown_failure_policy=unknown_failure_policy,
                            )
                else:
                    initial_recovery_attempt["stop_reason"] = generator_retry.error or generator_retry.summary or "Generator did not produce recovery code."
                    self._update_job(
                        job_id,
                        stage="generator",
                        progress=0.9,
                        message=generator_retry.error or generator_retry.summary or "Generator auto recovery did not produce runnable code.",
                        level="warning",
                        case_id=case_id,
                        suite_id=suite_id,
                    )
            if rerun and rerun.success:
                pass
            elif not triage.healer_allowed:
                healer_skip_reason = (
                    f"自动归因将失败分类为{_triage_category_zh(triage.category)}（{triage.category}），"
                    f"推荐{_triage_action_zh(triage.recommended_action)}；"
                    "Healer 不是该类失败的主要修复路径。"
                )
                self._update_job(
                    job_id,
                    stage="healer",
                    progress=0.9,
                    message=healer_skip_reason,
                    level="warning",
                    case_id=case_id,
                    suite_id=suite_id,
                )
            elif triage.should_rerun_planner or triage.should_rerun_generator:
                self._update_job(
                    job_id,
                    stage="healer",
                    progress=0.9,
                    message=(
                        "Healer is deferred until the automatic Planner/Generator recovery cycles finish; "
                        "the latest failure evidence will be sent to Healer if those cycles do not pass."
                    ),
                    level="info",
                    case_id=case_id,
                    suite_id=suite_id,
                )
            else:
                failed_runner_for_healer = rerun or runner
                latest_healing_input = prepare_healing_input(
                    failed_runner=failed_runner_for_healer,
                    current_plan=plan_markdown,
                    current_dsl=active_action_dsl,
                    current_code=active_generated_code,
                    live_reexploration_plan=planner_retry.plan_markdown if planner_retry else "",
                    baseline_requirement=baseline_healing_requirement,
                )
                healer_attempted = True
                current_healer_attempts += 1
                healer = self.run_healer(
                    HealerRequest(
                        instruction=effective_instruction,
                        initial_url=request.initial_url,
                        llm_provider=request.llm_provider,
                        llm_model=request.llm_model,
                        case_id=case_id,
                        platform_project_id=request.platform_project_id,
                        platform_suite_id=suite_id or request.platform_suite_id,
                        platform_case_id=suite_item_id or request.platform_case_id,
                        approved_plan=plan_markdown,
                        action_dsl=active_action_dsl,
                        generated_code=active_generated_code,
                        failure_context=failure_context,
                        healing_input=healing_input_dict(latest_healing_input),
                        repair_history=[
                            item.model_dump(mode="json", by_alias=True, exclude_none=True)
                            for item in repair_history
                        ],
                        immutable_manifest=immutable_manifest,
                        allow_full_spec_regeneration=allow_full_spec_regeneration,
                    ),
                    job_id=job_id,
                )
                if healer.success and healer.healed_code:
                    candidate_action_dsl = healer.healed_action_dsl or active_action_dsl
                    candidate_code_fingerprint = _recovery_code_fingerprint(healer.healed_code)
                    candidate_behavior_fingerprint = recovery_behavior_fingerprint(healer.healed_code)
                    no_progress_reason = ""
                    if candidate_code_fingerprint in seen_code_fingerprints:
                        no_progress_reason = "Healer returned a code version already executed in this recovery run."
                    elif (
                        recovery_requires_interaction_progress(triage.category)
                        and candidate_behavior_fingerprint in seen_behavior_fingerprints
                    ):
                        no_progress_reason = (
                            "Healer changed assertions or timing but did not add the missing executable interaction; "
                            "the no-progress candidate was rejected."
                        )
                    if no_progress_reason:
                        healer_skip_reason = no_progress_reason
                        initial_recovery_attempt["healer_strategy_switch_required"] = True
                        repair_history.append(
                            RepairAttempt(
                                attempt=len(repair_history) + 1,
                                failureFingerprint=latest_healing_input.failure.fingerprint,
                                strategy=healer.repair_layer or "healer",
                                patches=list(healer.patches),
                                patchFingerprint=healer.patch_fingerprint or healing_patch_fingerprint(healer.patches),
                                runnerSuccess=None,
                                resultFingerprint=latest_healing_input.failure.fingerprint,
                                activePageUrl=latest_healing_input.active_page.url,
                                stopReason=no_progress_reason,
                            )
                        )
                        latest_healing_input = persist_healing_progress(
                            latest_healing_input,
                            failed_runner_for_healer,
                            message=(
                                "Equivalent Healer candidate was rejected before Runner; "
                                "the next bounded Healer attempt must switch strategy."
                            ),
                        )
                    else:
                        healer_skip_reason = ""
                        seen_code_fingerprints.add(candidate_code_fingerprint)
                        seen_behavior_fingerprints.add(candidate_behavior_fingerprint)
                        active_action_dsl = candidate_action_dsl
                        active_generated_code = healer.healed_code
                        rerun = run_recovery_runner(code=active_generated_code, dsl=active_action_dsl, origin="healer")
                        initial_recovery_attempt["runner_success"] = rerun.success
                        next_healing_input = None
                        result_fingerprint = ""
                        evidence_fields: dict[str, object] = {}
                        if not rerun.success:
                            next_healing_input = prepare_healing_input(
                                failed_runner=rerun,
                                current_plan=plan_markdown,
                                current_dsl=active_action_dsl,
                                current_code=active_generated_code,
                                baseline_requirement=baseline_healing_requirement,
                            )
                            result_fingerprint = next_healing_input.failure.fingerprint
                            evidence_fields = healing_attempt_evidence(next_healing_input)
                        repair_history.append(
                            RepairAttempt(
                                attempt=len(repair_history) + 1,
                                failureFingerprint=latest_healing_input.failure.fingerprint,
                                strategy=healer.repair_layer or "healer",
                                patches=list(healer.patches),
                                patchFingerprint=healer.patch_fingerprint or healing_patch_fingerprint(healer.patches),
                                runnerSuccess=rerun.success,
                                resultFingerprint=result_fingerprint,
                                runnerReportPath=rerun.report_path,
                                activePageUrl=str(evidence_fields.get("active_page_url") or ""),
                                targetReverified=bool(evidence_fields.get("target_reverified")),
                                stateChangeConfirmed=bool(evidence_fields.get("state_change_confirmed")),
                                refreshConfirmed=bool(evidence_fields.get("refresh_confirmed")),
                            )
                        )
                        latest_healing_input = persist_healing_progress(
                            next_healing_input or latest_healing_input,
                            rerun,
                            message=(
                                "Healer repair passed Runner and was persisted as verified."
                                if rerun.success
                                else "Healer repair failed Runner; its Patch and fresh activePage evidence were persisted."
                            ),
                        )
                        if not rerun.success and result_fingerprint == repair_history[-1].failure_fingerprint:
                            initial_recovery_attempt["healer_strategy_escalation_required"] = True
                            latest_healing_input = persist_healing_progress(
                                latest_healing_input,
                                rerun,
                                message=(
                                    "The structured failure fingerprint repeated after a distinct Healer candidate; "
                                    "the next bounded attempt must switch repair layer instead of stopping immediately."
                                ),
                            )
                else:
                    healer_skip_reason = healer.error or healer.summary or "Healer 未产出可重跑的修复代码。"
                    initial_recovery_attempt["healer_strategy_switch_required"] = True
                    self._update_job(
                        job_id,
                        stage="healer",
                        progress=0.9,
                        message=healer_skip_reason,
                        level="warning",
                        case_id=case_id,
                        suite_id=suite_id,
                    )
                    repair_history.append(
                        RepairAttempt(
                            attempt=len(repair_history) + 1,
                            failureFingerprint=latest_healing_input.failure.fingerprint,
                            strategy=healer.repair_layer or "healer",
                            patches=list(healer.patches),
                            patchFingerprint=healer.patch_fingerprint or healing_patch_fingerprint(healer.patches),
                            runnerSuccess=None,
                            resultFingerprint=latest_healing_input.failure.fingerprint,
                            activePageUrl=latest_healing_input.active_page.url,
                            stopReason=healer_skip_reason,
                        )
                    )
                    latest_healing_input = persist_healing_progress(
                        latest_healing_input,
                        failed_runner_for_healer,
                        message=(
                            "Healer produced no executable structured repair; the rejected attempt was persisted "
                            "and the next bounded attempt must switch strategy."
                        ),
                    )
            if rerun and not rerun.success:
                seen_code_fingerprints.update(
                    _recovery_code_fingerprint(code)
                    for code in (generated_code, active_generated_code)
                    if code.strip()
                )
                seen_behavior_fingerprints.update(
                    recovery_behavior_fingerprint(code)
                    for code in (generated_code, active_generated_code)
                    if code.strip()
                )
                initial_failure_key = _recovery_semantic_failure_key(
                    runner,
                    str(initial_recovery_attempt.get("triage_category") or ""),
                )
                seen_failure_fingerprints = {initial_failure_key: 1}
                retry_fingerprint = _recovery_semantic_failure_key(rerun, triage.category)
                seen_failure_fingerprints[retry_fingerprint] = seen_failure_fingerprints.get(retry_fingerprint, 0) + 1
                for cycle in range(2, _auto_recovery_cycle_limit(request) + 1):
                    repeat_limit = 2 if retry_fingerprint in {
                        "detail_presentation_mismatch",
                        "search_result_selection_gap",
                        "post_login_intermediate_state",
                    } else 3
                    if seen_failure_fingerprints[retry_fingerprint] >= repeat_limit:
                        recovery_stop_reason = "The same semantic Runner failure repeated after regenerated code; ordinary Generator replay was stopped before another no-improvement run."
                        break
                    failure_context = _failure_context_from_runner(rerun)
                    triage = triage_runner_failure(
                        rerun,
                        generated_code=active_generated_code,
                        action_dsl=active_action_dsl,
                        approved_plan=plan_markdown,
                        failure_context=failure_context,
                        unknown_failure_policy=unknown_failure_policy,
                    )
                    recovery_attempt = {
                        "cycle": cycle,
                        "failure_fingerprint": retry_fingerprint,
                        "triage_category": triage.category,
                        "recommended_action": triage.recommended_action,
                    }
                    recovery_attempts.append(recovery_attempt)
                    if not (triage.should_rerun_planner or triage.should_rerun_generator):
                        recovery_stop_reason = (
                            "The next failure requires Healer or an environment response rather than another Planner/Generator replay."
                        )
                        recovery_attempt["stop_reason"] = recovery_stop_reason
                        break

                    if triage.should_rerun_planner:
                        planner_retry_attempted = True
                        planner_retry = self.run_planner(
                            PlannerRequest(
                                instruction=effective_instruction,
                                initial_url=request.initial_url,
                                llm_provider=request.llm_provider,
                                llm_model=request.llm_model,
                                case_id=case_id,
                                suite_id=suite_id,
                                suite_item_id=suite_item_id,
                                platform_project_id=request.platform_project_id,
                                platform_suite_id=suite_id or request.platform_suite_id,
                                platform_case_id=suite_item_id or request.platform_case_id,
                                existing_plan=plan_markdown,
                                revision_feedback=(
                                    f"Auto recovery cycle {cycle}: re-explore the live UI from this Runner failure.\n\n"
                                    f"{failure_context}"
                                ),
                                browser_headless=request.browser_headless,
                                explorer_enabled=True,
                                prepared_case_context=setup_context,
                                setup_action_dsl=setup_action_dsl,
                                resolve_route_assets=False,
                                allow_recovery_without_assets=True,
                                allow_setup_failure_reexplore=True,
                                allow_planner_recovery_fallback=request.allow_planner_recovery_fallback,
                                max_permission_mode=request.max_permission_mode,
                                allow_security_challenges=request.allow_security_challenges,
                            ),
                            job_id=job_id,
                        )
                        planner_retry_summary = _planner_retry_summary(planner_retry)
                        planner_retry_error = planner_retry.error or ""
                        recovery_attempt["planner_summary"] = planner_retry_summary
                        if not planner_retry.plan_markdown:
                            recovery_stop_reason = planner_retry_error or planner_retry_summary or "Planner did not produce a recovery plan."
                            recovery_attempt["stop_reason"] = recovery_stop_reason
                            break
                        plan_markdown = planner_retry.plan_markdown

                    generator_retry_attempted = True
                    generator_retry = self.run_generator(
                        GeneratorRequest(
                            instruction=effective_instruction,
                            initial_url=request.initial_url,
                            llm_provider=request.llm_provider,
                            llm_model=request.llm_model,
                            case_id=case_id,
                            suite_id=suite_id,
                            suite_item_id=suite_item_id,
                            platform_project_id=request.platform_project_id,
                            platform_suite_id=suite_id or request.platform_suite_id,
                            platform_case_id=suite_item_id or request.platform_case_id,
                            platform_scenario_id=request.platform_scenario_id,
                            platform_writeback_case_id=request.platform_writeback_case_id,
                            platform_writeback_enabled=request.platform_writeback_enabled,
                            approved_plan=_generator_recovery_plan(plan_markdown, triage.category, failure_context),
                            verify_with_runner=False,
                            browser_headless=request.browser_headless,
                            setup_action_dsl=setup_action_dsl,
                            setup_context=setup_context,
                            resolve_route_assets=False,
                        ),
                        job_id=job_id,
                    )
                    generator_retry_summary = generator_retry.summary
                    generator_retry_error = generator_retry.error or ""
                    recovery_attempt["generator_summary"] = generator_retry_summary
                    if not generator_retry.code.strip():
                        recovery_stop_reason = generator_retry.error or generator_retry.summary or "Generator did not produce recovery code."
                        recovery_attempt["stop_reason"] = recovery_stop_reason
                        break
                    candidate_fingerprint = _recovery_code_fingerprint(generator_retry.code)
                    if candidate_fingerprint in seen_code_fingerprints:
                        recovery_stop_reason = "Generator produced a code version already executed in this recovery run."
                        recovery_attempt["stop_reason"] = recovery_stop_reason
                        break
                    candidate_behavior = recovery_behavior_fingerprint(generator_retry.code)
                    if (
                        recovery_requires_interaction_progress(triage.category)
                        and candidate_behavior in seen_behavior_fingerprints
                    ):
                        recovery_stop_reason = (
                            "Generator produced another assertion/timeout variation without changing the missing interaction path."
                        )
                        recovery_attempt["stop_reason"] = recovery_stop_reason
                        break
                    seen_code_fingerprints.add(candidate_fingerprint)
                    seen_behavior_fingerprints.add(candidate_behavior)
                    active_generated_code = generator_retry.code
                    active_action_dsl = generator_retry.action_dsl or active_action_dsl
                    rerun = run_recovery_runner(code=active_generated_code, dsl=active_action_dsl, origin="generator")
                    recovery_attempt["runner_success"] = rerun.success
                    if rerun.success:
                        break
                    retry_fingerprint = _recovery_semantic_failure_key(rerun, triage.category)
                    seen_failure_fingerprints[retry_fingerprint] = seen_failure_fingerprints.get(retry_fingerprint, 0) + 1
                else:
                    recovery_stop_reason = "Automatic recovery reached its configured cycle limit."
            # Planner/Generator recovery is the first response to a stale or
            # missing target. If the refreshed run still fails, use the latest
            # evidence as a final Healer input instead of handing the failure
            # back to a tester.
            latest_failed_runner = rerun or runner
            if not latest_failed_runner.success:
                latest_failure_context = _failure_context_from_runner(latest_failed_runner)
                triage = triage_runner_failure(
                    latest_failed_runner,
                    generated_code=active_generated_code,
                    action_dsl=active_action_dsl,
                    approved_plan=plan_markdown,
                    failure_context=latest_failure_context,
                    unknown_failure_policy=unknown_failure_policy,
                )
            healer_cycle_limit = min(3, _auto_recovery_cycle_limit(request))
            while (
                not latest_failed_runner.success
                and triage is not None
                and triage.healer_allowed
                and current_healer_attempts < healer_cycle_limit
            ):
                latest_healing_input = prepare_healing_input(
                    failed_runner=latest_failed_runner,
                    current_plan=plan_markdown,
                    current_dsl=active_action_dsl,
                    current_code=active_generated_code,
                    live_reexploration_plan=planner_retry.plan_markdown if planner_retry else "",
                    baseline_requirement=baseline_healing_requirement,
                )
                latest_healing_input = persist_healing_progress(
                    latest_healing_input,
                    latest_failed_runner,
                    message="Healer received fresh activePage evidence for the next bounded repair attempt.",
                )
                healer_attempted = True
                current_healer_attempts += 1
                healer = self.run_healer(
                    HealerRequest(
                        instruction=effective_instruction,
                        initial_url=request.initial_url,
                        llm_provider=request.llm_provider,
                        llm_model=request.llm_model,
                        case_id=case_id,
                        platform_project_id=request.platform_project_id,
                        platform_suite_id=suite_id or request.platform_suite_id,
                        platform_case_id=suite_item_id or request.platform_case_id,
                        approved_plan=plan_markdown,
                        action_dsl=active_action_dsl,
                        generated_code=active_generated_code,
                        failure_context=_failure_context_from_runner(latest_failed_runner),
                        healing_input=healing_input_dict(latest_healing_input),
                        repair_history=repair_history_payload(),
                        immutable_manifest=immutable_manifest,
                        allow_full_spec_regeneration=allow_full_spec_regeneration,
                    ),
                    job_id=job_id,
                )
                if not (healer.success and healer.healed_code):
                    healer_skip_reason = healer.error or healer.summary or "Healer did not produce executable repair code."
                    repair_history.append(
                        RepairAttempt(
                            attempt=len(repair_history) + 1,
                            failureFingerprint=latest_healing_input.failure.fingerprint,
                            strategy=healer.repair_layer or "healer",
                            patches=list(healer.patches),
                            patchFingerprint=healer.patch_fingerprint or healing_patch_fingerprint(healer.patches),
                            runnerSuccess=None,
                            resultFingerprint=latest_healing_input.failure.fingerprint,
                            activePageUrl=latest_healing_input.active_page.url,
                            stopReason=healer_skip_reason,
                        )
                    )
                    latest_healing_input = persist_healing_progress(
                        latest_healing_input,
                        latest_failed_runner,
                        message=(
                            "Healer produced no executable structured repair; the rejected attempt was persisted "
                            "for the next bounded strategy."
                        ),
                    )
                    continue

                candidate_action_dsl = healer.healed_action_dsl or active_action_dsl
                healer_code_fingerprint = _recovery_code_fingerprint(healer.healed_code)
                healer_behavior_fingerprint = recovery_behavior_fingerprint(healer.healed_code)
                no_progress_reason = ""
                if healer_code_fingerprint in seen_code_fingerprints:
                    no_progress_reason = "Healer returned a code version already executed in this recovery run."
                elif (
                    recovery_requires_interaction_progress(triage.category)
                    and healer_behavior_fingerprint in seen_behavior_fingerprints
                ):
                    no_progress_reason = (
                        "Healer changed assertions or timing but did not add the missing executable interaction; "
                        "the no-progress candidate was rejected."
                    )
                if no_progress_reason:
                    healer_skip_reason = no_progress_reason
                    repair_history.append(
                        RepairAttempt(
                            attempt=len(repair_history) + 1,
                            failureFingerprint=latest_healing_input.failure.fingerprint,
                            strategy=healer.repair_layer or "healer",
                            patches=list(healer.patches),
                            patchFingerprint=healer.patch_fingerprint or healing_patch_fingerprint(healer.patches),
                            runnerSuccess=None,
                            resultFingerprint=latest_healing_input.failure.fingerprint,
                            activePageUrl=latest_healing_input.active_page.url,
                            stopReason=no_progress_reason,
                        )
                    )
                    latest_healing_input = persist_healing_progress(
                        latest_healing_input,
                        latest_failed_runner,
                        message=(
                            "Equivalent Healer candidate was rejected before Runner; "
                            "the next bounded attempt must switch strategy."
                        ),
                    )
                    continue

                healer_skip_reason = ""
                seen_code_fingerprints.add(healer_code_fingerprint)
                seen_behavior_fingerprints.add(healer_behavior_fingerprint)
                active_action_dsl = candidate_action_dsl
                active_generated_code = healer.healed_code
                rerun = run_recovery_runner(code=active_generated_code, dsl=active_action_dsl, origin="healer")
                latest_failed_runner = rerun
                next_healing_input = None
                result_fingerprint = ""
                evidence_fields: dict[str, object] = {}
                if not rerun.success:
                    next_healing_input = prepare_healing_input(
                        failed_runner=rerun,
                        current_plan=plan_markdown,
                        current_dsl=active_action_dsl,
                        current_code=active_generated_code,
                        live_reexploration_plan=planner_retry.plan_markdown if planner_retry else "",
                        baseline_requirement=baseline_healing_requirement,
                    )
                    result_fingerprint = next_healing_input.failure.fingerprint
                    evidence_fields = healing_attempt_evidence(next_healing_input)
                repair_history.append(
                    RepairAttempt(
                        attempt=len(repair_history) + 1,
                        failureFingerprint=latest_healing_input.failure.fingerprint,
                        strategy=healer.repair_layer or "healer",
                        patches=list(healer.patches),
                        patchFingerprint=healer.patch_fingerprint or healing_patch_fingerprint(healer.patches),
                        runnerSuccess=rerun.success,
                        resultFingerprint=result_fingerprint,
                        runnerReportPath=rerun.report_path,
                        activePageUrl=str(evidence_fields.get("active_page_url") or ""),
                        targetReverified=bool(evidence_fields.get("target_reverified")),
                        stateChangeConfirmed=bool(evidence_fields.get("state_change_confirmed")),
                        refreshConfirmed=bool(evidence_fields.get("refresh_confirmed")),
                    )
                )
                latest_healing_input = persist_healing_progress(
                    next_healing_input or latest_healing_input,
                    rerun,
                    message=(
                        "Healer repair passed Runner and was persisted as verified."
                        if rerun.success
                        else "Healer repair failed Runner; its Patch and fresh activePage evidence were persisted."
                    ),
                )
                if recovery_attempts:
                    recovery_attempts[-1]["healer_attempted"] = True
                    recovery_attempts[-1]["runner_success"] = rerun.success
                if rerun.success:
                    break
                if result_fingerprint == repair_history[-1].failure_fingerprint:
                    if recovery_attempts:
                        recovery_attempts[-1]["healer_strategy_escalation_required"] = True
                    latest_healing_input = persist_healing_progress(
                        latest_healing_input,
                        rerun,
                        message=(
                            "The same structured failure remains after a different executable repair. "
                            "Repair history now requires the next Healer attempt to escalate its layer."
                        ),
                    )
                latest_failure_context = _failure_context_from_runner(rerun)
                triage = triage_runner_failure(
                    rerun,
                    generated_code=active_generated_code,
                    action_dsl=active_action_dsl,
                    approved_plan=plan_markdown,
                    failure_context=latest_failure_context,
                    unknown_failure_policy=unknown_failure_policy,
                )
            if current_healer_attempts >= healer_cycle_limit and not latest_failed_runner.success and not recovery_stop_reason:
                recovery_stop_reason = "Automatic Healer reached the P0-Final repair-attempt limit."
        elif not runner.success:
            healer_skip_reason = "全自动 Healer 未开启，因此未运行 Healer。"
            self._update_job(
                job_id,
                stage="healer",
                progress=0.9,
                message=healer_skip_reason,
                level="warning",
                case_id=case_id,
                suite_id=suite_id,
            )
        final_runner = rerun or runner
        if not final_runner.success:
            latest_healing_input = prepare_healing_input(
                failed_runner=final_runner,
                current_plan=final_plan_markdown,
                current_dsl=final_action_dsl,
                current_code=final_generated_code,
                live_reexploration_plan=planner_retry.plan_markdown if planner_retry else "",
                baseline_requirement=baseline_healing_requirement,
            )
            latest_healing_input = persist_healing_progress(
                latest_healing_input,
                final_runner,
                message="Final failed Runner evidence and complete repair history were persisted for classification.",
            )
        healing_outcome = classify_healing_outcome(
            runner=final_runner,
            healing_input=latest_healing_input,
            repair_history=repair_history,
            generated_code=final_generated_code,
            action_dsl=final_action_dsl,
            report_path=final_runner.report_path,
            triage=triage,
        )
        repair_episode = None
        if final_runner.success and latest_healing_input is not None and healer is not None:
            repair_episode = build_repair_episode_export(
                healing_input=latest_healing_input,
                triage=triage,
                healer=healer,
                runner=final_runner,
                repair_history=repair_history,
                before_code=generated_code,
                after_code=final_generated_code,
                action_dsl=final_action_dsl,
                initial_url=request.initial_url or "",
                job_id=job_id,
                case_id=case_id,
            )
            if repair_episode is not None:
                healing_outcome = healing_outcome.model_copy(
                    update={"repair_episode_id": repair_episode.episode_id}
                )
        # Verified source/evidence is written back by the external test
        # platform.  Agent execution state below remains available for the
        # current job, but no local case/version artifact is created.
        verified_version: dict[str, Any] = {}
        final_state = self.get_case_state(case_id)
        saved_final_state = self._update_case(
            final_state,
            stage=("runner_passed" if final_runner.success else healing_outcome.status.lower()),
            message=healing_outcome.summary,
            harness_event_data={
                "event_type": "repair_verified" if repair_episode else "terminal_classified",
                "attempt_number": len(repair_history),
                "failure_fingerprint": (
                    latest_healing_input.failure.fingerprint if latest_healing_input else ""
                ),
                "triage_category": triage.category if triage else "",
                "normalized_category": normalized_failure_category(
                    triage.category if triage else "unknown",
                    terminal_status=healing_outcome.status,
                    is_environment_blocker=bool(triage and triage.is_environment_blocker),
                ),
                "recovery_owner": triage.recommended_owner if triage else "runner",
                "decision": "export_verified_repair_episode" if repair_episode else "publish_terminal_status",
                "reason": healing_outcome.summary,
                "patch_scope": repair_episode.patch_scope if repair_episode else "NONE",
                "before_code_hash": repair_episode.before_code_hash if repair_episode else "",
                "after_code_hash": repair_episode.after_code_hash if repair_episode else "",
                "terminal_status": healing_outcome.status,
                "internal_only": healing_outcome.status not in {"PASSED", "SUT_DEFECT", "HUMAN_BLOCKED"},
            },
            immutable_expectations=(
                [
                    item.model_dump(mode="json", by_alias=True, exclude_none=True)
                    for item in latest_healing_input.requirement.immutable_expectations
                ]
                if latest_healing_input
                else final_state.immutable_expectations
            ),
            repair_history=[
                item.model_dump(mode="json", by_alias=True, exclude_none=True)
                for item in repair_history
            ],
            immutable_manifest=immutable_manifest,
            repair_episodes=(
                [*final_state.repair_episodes, repair_episode]
                if repair_episode is not None
                else final_state.repair_episodes
            ),
            terminal_status=healing_outcome.status,
            public_outcome=healing_outcome.model_dump(mode="json", by_alias=True, exclude_none=True),
            verified_action_dsl=final_action_dsl if final_runner.success else final_state.verified_action_dsl,
            verified_generated_code=final_generated_code if final_runner.success else final_state.verified_generated_code,
            verified_version_id=str(verified_version.get("version_id") or final_state.verified_version_id),
        )
        return {
            "runner": runner,
            "healer": healer,
            "rerun": rerun,
            "final_runner": final_runner,
            "triage": triage,
            "healer_attempted": healer_attempted,
            "healing_started": healing_started,
            "healer_skip_reason": healer_skip_reason,
            "planner_retry_attempted": planner_retry_attempted,
            "planner_retry_success": bool(planner_retry and planner_retry.plan_markdown) if planner_retry else None,
            "planner_retry_summary": planner_retry_summary,
            "planner_retry_error": planner_retry_error,
            "generator_retry_attempted": generator_retry_attempted,
            "generator_retry_success": generator_retry.success if generator_retry else None,
            "generator_retry_summary": generator_retry_summary,
            "generator_retry_error": generator_retry_error,
            "auto_recovery_attempts": recovery_attempts,
            "auto_recovery_stop_reason": recovery_stop_reason,
            "repair_history": [
                item.model_dump(mode="json", by_alias=True, exclude_none=True)
                for item in repair_history
            ],
            "healing_input": healing_input_dict(latest_healing_input) if latest_healing_input else {},
            "healing_outcome": healing_outcome.model_dump(mode="json", by_alias=True, exclude_none=True),
            "repair_episode": (
                repair_episode.model_dump(mode="json", by_alias=True, exclude_none=True)
                if repair_episode is not None
                else {}
            ),
            "immutable_manifest": immutable_manifest.model_dump(
                mode="json", by_alias=True, exclude_none=True
            ),
            "harness_timeline": _merge_harness_timeline(
                saved_final_state.harness_timeline,
                (load_job_state(job_id).harness_timeline if load_job_state(job_id) else []),
            ),
            "terminal_status": healing_outcome.status,
            "verified_version": verified_version,
            "final_plan_markdown": final_plan_markdown,
            "final_action_dsl": final_action_dsl,
            "final_generated_code": final_generated_code,
            "final_code_origin": final_code_origin,
            "final_code_verified": bool(final_runner.success and final_generated_code.strip()),
            "success": bool(final_runner.success),
        }

    def _run_full_agent_runner_with_heal(
        self,
        *,
        request: FullAgentRunRequest,
        job_id: str,
        case_id: str,
        instruction: str,
        generated_code: str,
        plan_markdown: str,
        action_dsl: str,
        suite_id: str = "",
        suite_item_id: str = "",
        setup_action_dsl: str = "",
        setup_context: str = "",
        initial_proposal_failure: str = "",
        initial_failure_type: str = "GENERATED_SPEC_INVALID",
        enforce_recovery_semantic_contract: bool = False,
    ) -> dict[str, Any]:
        """Run a bounded success-first stream of distinct candidates.

        Every failed Runner result is triaged again. Exactly one owner proposes
        the next candidate; Planner-owned recovery uses Generator only as the
        compilation stage for the refreshed plan. Rejected proposals do not
        consume Runner budget and are fed back with an explicit strategy delta.
        """

        effective_instruction = _instruction_with_runtime_auth_context(instruction)
        initial_state = self._ensure_case_state(
            case_id=case_id,
            instruction=instruction,
            initial_url=request.initial_url,
            platform_project_id=request.platform_project_id,
            platform_suite_id=suite_id or request.platform_suite_id,
            platform_case_id=suite_item_id or request.platform_case_id,
        )
        derived_manifest = build_immutable_expectation_manifest(
            requirement=instruction,
            generation_context=request.generation_context,
        )
        immutable_manifest = derived_manifest
        stored_manifest = initial_state.immutable_manifest
        stored_contract = (
            stored_manifest.model_dump(mode="json", by_alias=True, exclude={"frozen_at"})
            if stored_manifest is not None
            else None
        )
        derived_contract = derived_manifest.model_dump(
            mode="json",
            by_alias=True,
            exclude={"frozen_at"},
        )
        if stored_contract != derived_contract:
            self._update_case(
                initial_state,
                stage="intent_manifest_frozen",
                message=(
                    "Harness derived the current immutable intent contract from the original Requirement before recovery began."
                ),
                immutable_manifest=immutable_manifest,
            )
        unknown_failure_policy = request.unknown_failure_policy or "single_diagnostic_heal"
        allow_full_spec_regeneration = (
            request.allow_full_spec_regeneration
            if request.allow_full_spec_regeneration is not None
            else True
        )
        active_plan = plan_markdown
        active_dsl = action_dsl
        active_code = generated_code
        active_origin = "action_dsl"
        last_executed_plan = active_plan
        last_executed_dsl = active_dsl
        last_executed_code = active_code
        last_executed_origin = active_origin
        initial_code = generated_code
        candidate_results: list[RunnerResult] = []
        recovery_attempts: list[dict[str, Any]] = []
        proposal_attempts: list[dict[str, Any]] = []
        proposal_rejections: list[dict[str, Any]] = []
        repair_history: list[RepairAttempt] = []
        persisted_state = self.get_case_state(case_id)
        for item in persisted_state.repair_history:
            try:
                repair_history.append(RepairAttempt.model_validate(item))
            except (TypeError, ValueError):
                continue
        seen_code_fingerprints: set[str] = set()
        seen_strategy_keys: set[tuple[str, str, str]] = set()
        seen_recovery_request_keys: set[tuple[str, str, str]] = set()
        rejected_output_signature_counts: dict[tuple[str, str, str], int] = {}
        failed_progress_by_failure: dict[str, set[str]] = {}
        failure_repeat_counts: dict[str, int] = {}
        attempted_owners: list[str] = []
        attempted_strategies: list[str] = []
        pending_failure_key = ""
        pending_recovery_strategy = ""
        latest_triage: FailureTriageResult | None = None
        latest_healing_input: HealingInput | None = None
        latest_healer: HealerRunResult | None = None
        latest_planner: PlannerRunResult | None = None
        latest_generator: GeneratedTestResult | None = None
        pending_repair_attempt: RepairAttempt | None = None
        stop_reason = ""
        recovery_started_at = time.monotonic()

        def run_recovery_runner(*, code: str, dsl: str, origin: str) -> RunnerResult:
            nonlocal active_code, active_dsl, active_plan, active_origin
            result = self.run_runner(
                RunnerRequest(
                    instruction=effective_instruction,
                    initial_url=request.initial_url,
                    generated_code=code,
                    generated_code_origin=origin,
                    case_id=case_id,
                    platform_project_id=request.platform_project_id,
                    platform_suite_id=suite_id or request.platform_suite_id,
                    platform_case_id=suite_item_id or request.platform_case_id,
                    browser_headless=request.browser_headless,
                    plan_markdown=active_plan,
                    action_dsl=dsl,
                    llm_provider=request.llm_provider or "",
                    llm_model=request.llm_model or "",
                    immutable_manifest=immutable_manifest,
                    unknown_failure_policy=unknown_failure_policy,
                ),
                job_id=job_id,
            )
            executed_state = self.get_case_state(case_id)
            active_code = executed_state.generated_code or code
            active_dsl = executed_state.action_dsl or dsl
            active_plan = executed_state.plan_markdown or active_plan
            active_origin = executed_state.generated_code_origin or origin
            return result

        candidate_budget = min(
            MAX_FULL_AUTO_RUNNER_CANDIDATES,
            max(1, int(request.auto_recovery_max_cycles or DEFAULT_AUTO_RECOVERY_MAX_CYCLES)),
        )
        proposal_budget = min(
            MAX_RECOVERY_MAX_PROPOSALS_PER_FAILURE,
            max(
                1,
                int(
                    request.recovery_max_proposals_per_failure
                    or DEFAULT_RECOVERY_MAX_PROPOSALS_PER_FAILURE
                ),
            ),
        )
        # A staged Generator output rejected before Runner is already Proposal
        # #1. The per-failure budget caps total owner proposals, not additional
        # samples after that rejected output.
        initial_gate_proposal_consumed = bool(initial_proposal_failure)
        elapsed_budget = max(60, int(request.closed_loop_max_elapsed_seconds or 43200))
        stagnant_budget = max(1, int(request.recovery_max_stagnant_failures or candidate_budget))
        failure_context = initial_proposal_failure
        forced_initial_gate_error = initial_proposal_failure
        current_owner = ""
        current_failure_type = ""
        current_failure_fingerprint = ""
        runner: RunnerResult | None = None

        while len(candidate_results) < candidate_budget:
            self._raise_if_cancelled(job_id)
            if time.monotonic() - recovery_started_at >= elapsed_budget:
                stop_reason = "Success-first recovery elapsed-time budget exhausted."
                break

            category = latest_triage.category if latest_triage is not None else "generated_spec_invalid"
            code_fingerprint = _recovery_code_fingerprint(active_code)
            behavior_fingerprint = recovery_behavior_fingerprint(active_code)
            progress_fingerprint = recovery_progress_fingerprint(
                active_code,
                action_dsl=active_dsl,
                category=category,
                plan_markdown=active_plan,
            )
            candidate_gate_error = forced_initial_gate_error or _recovery_candidate_gate_error(
                code=active_code,
                action_dsl=active_dsl,
                requirement=instruction,
                approved_plan=active_plan,
                immutable_manifest=immutable_manifest,
                # The initial staged pipeline already performs business coverage
                # validation. A separate initial-gate entrypoint below handles
                # pre-Runner coverage failures. Recovery-owner candidates defer
                # duplicate TS/DSL/Manifest checks to the authoritative Runner
                # preflight, which receives the frozen Manifest on every call.
                enforce_semantic_contract=enforce_recovery_semantic_contract,
                enforce_static_validation=False,
            )
            forced_initial_gate_error = ""
            if not candidate_gate_error and code_fingerprint in seen_code_fingerprints:
                candidate_gate_error = "PROPOSAL_DUPLICATE_CODE: the same Runner candidate already executed."
            if (
                not candidate_gate_error
                and pending_failure_key
                and progress_fingerprint in failed_progress_by_failure.get(pending_failure_key, set())
            ):
                candidate_gate_error = (
                    "PROPOSAL_NO_PROGRESS: the candidate repeats a category-specific strategy that already failed Runner."
                )

            if not candidate_gate_error:
                seen_code_fingerprints.add(code_fingerprint)
                runner = run_recovery_runner(code=active_code, dsl=active_dsl, origin=active_origin)
                last_executed_plan = active_plan
                last_executed_dsl = active_dsl
                last_executed_code = active_code
                last_executed_origin = active_origin
                seen_code_fingerprints.add(_recovery_code_fingerprint(last_executed_code))
                candidate_results.append(runner)
                candidate_number = len(candidate_results)
                recovery_attempts.append(
                    {
                        "candidate": candidate_number,
                        "code_fingerprint": code_fingerprint,
                        "behavior_fingerprint": behavior_fingerprint,
                        "progress_fingerprint": progress_fingerprint,
                        "origin": active_origin,
                        "runner_success": runner.success,
                    }
                )
                if pending_repair_attempt is not None:
                    result_fingerprint = ""
                    evidence_fields: dict[str, object] = {}
                    if not runner.success:
                        post_repair_input = build_healing_input(
                            requirement=instruction,
                            planner_markdown=last_executed_plan,
                            action_dsl=last_executed_dsl,
                            playwright_code=last_executed_code,
                            runner=runner,
                            repair_history=repair_history,
                            immutable_manifest=immutable_manifest,
                        )
                        result_fingerprint = post_repair_input.failure.fingerprint
                        evidence_fields = healing_attempt_evidence(post_repair_input)
                        latest_healing_input = post_repair_input
                    repair_history.append(
                        pending_repair_attempt.model_copy(
                            update={
                                "runner_success": runner.success,
                                "result_fingerprint": result_fingerprint,
                                "runner_report_path": runner.report_path,
                                "active_page_url": str(evidence_fields.get("active_page_url") or ""),
                                "target_reverified": bool(evidence_fields.get("target_reverified")),
                                "state_change_confirmed": bool(evidence_fields.get("state_change_confirmed")),
                                "refresh_confirmed": bool(evidence_fields.get("refresh_confirmed")),
                            }
                        )
                    )
                    pending_repair_attempt = None
                if runner.success:
                    break

                failure_context = _failure_context_from_runner(runner)
                latest_triage = triage_runner_failure(
                    runner,
                    generated_code=active_code,
                    action_dsl=active_dsl,
                    approved_plan=active_plan,
                    failure_context=failure_context,
                    unknown_failure_policy=unknown_failure_policy,
                )
                current_owner = _single_recovery_owner(latest_triage)
                current_failure_type = _runner_failure_type(runner, latest_triage)
                current_failure_fingerprint = _recovery_failure_fingerprint(runner)
                manifest_recovery_key = _immutable_manifest_recovery_key(runner, immutable_manifest)
                semantic_failure_key = _recovery_semantic_failure_key(runner, latest_triage.category)
                pending_failure_key = (
                    manifest_recovery_key
                    or f"{current_failure_type}:{semantic_failure_key}"
                )
                pending_recovery_strategy = f"{current_owner}:{latest_triage.recommended_action}"
                failed_progress_by_failure.setdefault(pending_failure_key, set()).add(
                    recovery_progress_fingerprint(
                        active_code,
                        action_dsl=active_dsl,
                        category=latest_triage.category,
                        plan_markdown=active_plan,
                    )
                )
                failure_repeat_counts[pending_failure_key] = failure_repeat_counts.get(pending_failure_key, 0) + 1
                recovery_attempts[-1].update(
                    {
                        "failure_type": current_failure_type,
                        "triage_category": latest_triage.category,
                        "recovery_owner": current_owner,
                        "failure_fingerprint": current_failure_fingerprint,
                    }
                )
                if len(candidate_results) >= candidate_budget:
                    stop_reason = "Runner candidate budget exhausted before a verified PASS."
                    break
                if current_owner == "stop":
                    stop_reason = latest_triage.summary or "Failure triage selected an explicit blocker."
                    break
                effective_stagnant_budget = (
                    min(stagnant_budget, 3)
                    if pending_failure_key.startswith("immutable-assertion:")
                    else stagnant_budget
                )
                if failure_repeat_counts[pending_failure_key] >= effective_stagnant_budget:
                    stop_reason = (
                        "Recovery stopped after the configured number of distinct strategies produced "
                        "the same failure evidence without progress."
                    )
                    break
            else:
                if latest_triage is None:
                    failure_context = candidate_gate_error
                    current_owner = "generator"
                    current_failure_type = initial_failure_type or "GENERATED_SPEC_INVALID"
                    current_failure_fingerprint = hashlib.sha256(
                        candidate_gate_error.encode("utf-8")
                    ).hexdigest()[:16]
                    pending_failure_key = f"{current_failure_type}:{current_failure_fingerprint}"
                    pending_recovery_strategy = "generator:repair_rejected_initial_proposal"
                    latest_triage = FailureTriageResult(
                        category="generated_spec_invalid",
                        normalized_category="TEST_IMPLEMENTATION_ERROR",
                        confidence=1.0,
                        summary=candidate_gate_error,
                        recommended_action="regenerate_from_static_gate_evidence",
                        recommended_owner="generator",
                        healer_allowed=False,
                        should_rerun_generator=True,
                        reasons=[candidate_gate_error],
                        evidence=[candidate_gate_error],
                    )
                rejected_record = {
                    "owner": current_owner or "generator",
                    "failure_fingerprint": current_failure_fingerprint,
                    "reason": candidate_gate_error,
                    "candidate_fingerprint": code_fingerprint,
                    "runner_consumed": False,
                }
                proposal_rejections.append(rejected_record)
                proposal_attempts.append(
                    {
                        "proposal": len(proposal_attempts) + 1,
                        "episode_proposal": 0,
                        "owner": current_owner or "generator",
                        "failure_fingerprint": current_failure_fingerprint,
                        "failure_type": current_failure_type,
                        "strategy": pending_recovery_strategy,
                        "candidate_fingerprint": code_fingerprint,
                        "progress_fingerprint": progress_fingerprint,
                        "accepted": False,
                        "rejection_reason": candidate_gate_error,
                    }
                )

            if stop_reason:
                break
            if latest_triage is None or not current_owner:
                stop_reason = "Recovery could not establish a failure owner from the latest evidence."
                break
            if current_owner == "healer" and not request.auto_heal:
                stop_reason = "Failure triage selected Healer, but automatic healing is disabled for this run."
                break

            self._update_job(
                job_id,
                stage=f"{current_owner}_recovery",
                progress=min(0.95, 0.8 + len(candidate_results) * 0.005),
                message=(
                    f"Candidate #{len(candidate_results)} failed as {current_failure_type}; "
                    f"latest evidence routed the next proposal to {current_owner}."
                ),
                case_id=case_id,
                suite_id=suite_id,
                artifact_refs={
                    "runner_candidate_count": len(candidate_results),
                    "proposal_rejection_count": len(proposal_rejections),
                },
                harness_event_data={
                    "event_type": "success_first_recovery_routed",
                    "attempt_number": len(candidate_results),
                    "failure_fingerprint": current_failure_fingerprint,
                    "triage_category": latest_triage.category,
                    "normalized_category": latest_triage.normalized_category,
                    "recovery_owner": current_owner,
                    "decision": latest_triage.recommended_action,
                    "reason": latest_triage.summary,
                    "internal_only": True,
                },
            )

            failing_code = active_code
            failing_dsl = active_dsl
            failing_plan = active_plan
            accepted_proposal = False
            episode_rejections = [
                str(item.get("reason") or "")
                for item in proposal_rejections
                if item.get("failure_fingerprint") == current_failure_fingerprint
            ]
            episode_proposal_budget = max(
                0,
                proposal_budget - (1 if initial_gate_proposal_consumed else 0),
            )
            initial_gate_proposal_consumed = False
            for proposal_number in range(1, episode_proposal_budget + 1):
                self._raise_if_cancelled(job_id)
                if time.monotonic() - recovery_started_at >= elapsed_budget:
                    stop_reason = "Success-first recovery elapsed-time budget exhausted."
                    break
                strategy_id = _recovery_strategy_id(
                    current_owner,
                    latest_triage.category,
                    proposal_number + max(
                        0,
                        failure_repeat_counts.get(pending_failure_key, 0) - 1,
                    ),
                )
                recovery_request_key = (
                    pending_failure_key,
                    recovery_progress_fingerprint(
                        failing_code,
                        action_dsl=failing_dsl,
                        category=latest_triage.category,
                        plan_markdown=failing_plan,
                    ),
                    strategy_id,
                )
                if recovery_request_key in seen_recovery_request_keys:
                    rejection_reason = (
                        "PROPOSAL_DUPLICATE_REQUEST: identical evidence, failing behavior, and strategy already ran."
                    )
                    proposal_rejections.append(
                        {
                            "owner": current_owner,
                            "failure_fingerprint": current_failure_fingerprint,
                            "strategy": strategy_id,
                            "reason": rejection_reason,
                            "runner_consumed": False,
                        }
                    )
                    episode_rejections.append(rejection_reason)
                    continue
                seen_recovery_request_keys.add(recovery_request_key)
                attempted_owners.append(current_owner)
                attempted_strategies.append(strategy_id)

                first_diagnostic = runner.failure_diagnostics[0] if runner and runner.failure_diagnostics else None
                failed_action_index: int | None = None
                failed_action: dict[str, Any] = {}
                latest_evidence = list(latest_triage.evidence)
                latest_failure_stage = "proposal_gate" if runner is None else "runner"
                if first_diagnostic is not None:
                    latest_failure_stage = first_diagnostic.failure_stage or latest_failure_stage
                    raw_index = first_diagnostic.run_context.get("action_index")
                    if isinstance(raw_index, int):
                        failed_action_index = raw_index
                    failed_action = {
                        **dict(first_diagnostic.original_strategy or {}),
                        **dict(first_diagnostic.semantic_target or {}),
                    }
                    latest_evidence.extend(
                        value
                        for value in (
                            first_diagnostic.message,
                            first_diagnostic.current_url,
                            first_diagnostic.page_title,
                            first_diagnostic.recommended_repair,
                        )
                        if value
                    )
                dossier = RecoveryDossier(
                    attempt_number=len(proposal_attempts) + 1,
                    latest_failure_summary=failure_context or latest_triage.summary,
                    latest_failure_stage=latest_failure_stage,
                    latest_failure_type=current_failure_type,
                    latest_failure_category=latest_triage.category,
                    latest_failure_fingerprint=current_failure_fingerprint,
                    failed_action_index=failed_action_index,
                    failed_action=failed_action,
                    latest_evidence=list(dict.fromkeys(latest_evidence))[-12:],
                    previous_candidate_code=failing_code,
                    previous_action_dsl=failing_dsl,
                    previous_candidate_fingerprint=_recovery_code_fingerprint(failing_code),
                    previous_behavior_fingerprint=recovery_progress_fingerprint(
                        failing_code,
                        action_dsl=failing_dsl,
                        category=latest_triage.category,
                        plan_markdown=failing_plan,
                    ),
                    attempted_owners=list(dict.fromkeys(attempted_owners))[-12:],
                    attempted_strategies=attempted_strategies[-20:],
                    proposal_rejections=episode_rejections[-12:],
                    latest_progress_delta=[
                        f"Required strategy: {strategy_id}",
                        *([f"Last rejected proposal: {episode_rejections[-1]}"] if episode_rejections else []),
                    ],
                )
                feedback = (
                    "Use this success-first recovery strategy and return a complete, materially different proposal: "
                    f"{strategy_id}.\nLatest failure evidence:\n{failure_context[-16000:]}"
                )
                if episode_rejections:
                    feedback += "\nRejected proposals (do not repeat):\n- " + "\n- ".join(episode_rejections[-8:])

                proposed_plan = failing_plan
                proposed_dsl = failing_dsl
                proposed_code = ""
                proposed_origin = current_owner
                proposed_repair_attempt: RepairAttempt | None = None
                owner_error = ""

                if current_owner == "planner":
                    latest_planner = self.run_planner(
                        PlannerRequest(
                            instruction=effective_instruction,
                            initial_url=request.initial_url,
                            llm_provider=request.llm_provider,
                            llm_model=request.llm_model,
                            case_id=case_id,
                            suite_id=suite_id,
                            suite_item_id=suite_item_id,
                            platform_project_id=request.platform_project_id,
                            platform_suite_id=suite_id or request.platform_suite_id,
                            platform_case_id=suite_item_id or request.platform_case_id,
                            existing_plan=failing_plan,
                            revision_feedback=feedback,
                            browser_headless=request.browser_headless,
                            explorer_enabled=True,
                            prepared_case_context=setup_context,
                            setup_action_dsl=setup_action_dsl,
                            generation_context=request.generation_context,
                            resolve_route_assets=False,
                            allow_recovery_without_assets=True,
                            allow_setup_failure_reexplore=True,
                            allow_planner_recovery_fallback=request.allow_planner_recovery_fallback,
                            max_permission_mode=request.max_permission_mode,
                            allow_security_challenges=request.allow_security_challenges,
                        ),
                        job_id=job_id,
                    )
                    proposed_plan = latest_planner.plan_markdown.strip()
                    if not proposed_plan:
                        owner_error = latest_planner.error or _planner_retry_summary(latest_planner) or "Planner produced no plan."
                    else:
                        latest_generator = self.run_generator(
                            GeneratorRequest(
                                instruction=effective_instruction,
                                initial_url=request.initial_url,
                                llm_provider=request.llm_provider,
                                llm_model=request.llm_model,
                                case_id=case_id,
                                suite_id=suite_id,
                                suite_item_id=suite_item_id,
                                platform_project_id=request.platform_project_id,
                                platform_suite_id=suite_id or request.platform_suite_id,
                                platform_case_id=suite_item_id or request.platform_case_id,
                                platform_scenario_id=request.platform_scenario_id,
                                platform_writeback_case_id=request.platform_writeback_case_id,
                                platform_writeback_enabled=request.platform_writeback_enabled,
                                approved_plan=_generator_recovery_plan(
                                    proposed_plan, latest_triage.category, failure_context
                                ),
                                verify_with_runner=False,
                                browser_headless=request.browser_headless,
                                setup_action_dsl=setup_action_dsl,
                                setup_context=setup_context,
                                resolve_route_assets=False,
                                recovery_dossier=dossier,
                                generation_context=request.generation_context,
                            ),
                            job_id=job_id,
                        )
                        proposed_code = latest_generator.code
                        proposed_dsl = latest_generator.action_dsl or failing_dsl
                        owner_error = latest_generator.error or latest_generator.summary
                    proposed_origin = "generator"
                elif current_owner == "generator":
                    latest_generator = self.run_generator(
                        GeneratorRequest(
                            instruction=effective_instruction,
                            initial_url=request.initial_url,
                            llm_provider=request.llm_provider,
                            llm_model=request.llm_model,
                            case_id=case_id,
                            suite_id=suite_id,
                            suite_item_id=suite_item_id,
                            platform_project_id=request.platform_project_id,
                            platform_suite_id=suite_id or request.platform_suite_id,
                            platform_case_id=suite_item_id or request.platform_case_id,
                            platform_scenario_id=request.platform_scenario_id,
                            platform_writeback_case_id=request.platform_writeback_case_id,
                            platform_writeback_enabled=request.platform_writeback_enabled,
                            approved_plan=_generator_recovery_plan(
                                failing_plan, latest_triage.category, failure_context
                            ),
                            verify_with_runner=False,
                            browser_headless=request.browser_headless,
                            setup_action_dsl=setup_action_dsl,
                            setup_context=setup_context,
                            resolve_route_assets=False,
                            recovery_dossier=dossier,
                            generation_context=request.generation_context,
                        ),
                        job_id=job_id,
                    )
                    proposed_code = latest_generator.code
                    proposed_dsl = latest_generator.action_dsl or failing_dsl
                    owner_error = latest_generator.error or latest_generator.summary
                    proposed_origin = "generator"
                else:
                    latest_healing_input = build_healing_input(
                        requirement=instruction,
                        planner_markdown=failing_plan,
                        action_dsl=failing_dsl,
                        playwright_code=failing_code,
                        runner=runner or RunnerResult(
                            success=False,
                            summary=failure_context or latest_triage.summary,
                            error=failure_context or latest_triage.summary,
                        ),
                        repair_history=repair_history,
                        immutable_manifest=immutable_manifest,
                    )
                    healer_failure_context = feedback
                    latest_healer = self.run_healer(
                        HealerRequest(
                            instruction=effective_instruction,
                            initial_url=request.initial_url,
                            llm_provider=request.llm_provider,
                            llm_model=request.llm_model,
                            case_id=case_id,
                            platform_project_id=request.platform_project_id,
                            platform_suite_id=suite_id or request.platform_suite_id,
                            platform_case_id=suite_item_id or request.platform_case_id,
                            approved_plan=failing_plan,
                            action_dsl=failing_dsl,
                            generated_code=failing_code,
                            failure_context=healer_failure_context,
                            healing_input=healing_input_dict(latest_healing_input),
                            repair_history=[
                                item.model_dump(mode="json", by_alias=True, exclude_none=True)
                                for item in repair_history
                            ],
                            immutable_manifest=immutable_manifest,
                            allow_full_spec_regeneration=allow_full_spec_regeneration,
                        ),
                        job_id=job_id,
                    )
                    proposed_code = latest_healer.healed_code
                    proposed_dsl = latest_healer.healed_action_dsl or failing_dsl
                    owner_error = latest_healer.error or latest_healer.summary
                    proposed_origin = "healer"
                    if latest_healer.success and proposed_code.strip():
                        proposed_repair_attempt = RepairAttempt(
                            attempt=len(repair_history) + 1,
                            failureFingerprint=latest_healing_input.failure.fingerprint,
                            strategy=latest_healer.repair_layer or strategy_id,
                            patches=list(latest_healer.patches),
                            patchFingerprint=(
                                latest_healer.patch_fingerprint
                                or healing_patch_fingerprint(latest_healer.patches)
                            ),
                        )

                proposed_code_fingerprint = _recovery_code_fingerprint(proposed_code)
                proposed_progress_fingerprint = recovery_progress_fingerprint(
                    proposed_code,
                    action_dsl=proposed_dsl,
                    category=latest_triage.category,
                    plan_markdown=proposed_plan,
                )
                rejection_reason = _recovery_candidate_gate_error(
                    code=proposed_code,
                    action_dsl=proposed_dsl,
                    requirement=instruction,
                    approved_plan=proposed_plan,
                    immutable_manifest=immutable_manifest,
                    enforce_semantic_contract=enforce_recovery_semantic_contract,
                    enforce_static_validation=False,
                    enforce_manifest_validation=True,
                )
                if not rejection_reason and proposed_code_fingerprint in seen_code_fingerprints:
                    rejection_reason = "PROPOSAL_DUPLICATE_CODE: duplicate of a previously executed Runner candidate."
                strategy_key = (
                    pending_failure_key,
                    proposed_progress_fingerprint,
                    strategy_id,
                )
                if not rejection_reason and strategy_key in seen_strategy_keys:
                    rejection_reason = (
                        "PROPOSAL_DUPLICATE_STRATEGY: this failure/progress/strategy combination already failed."
                    )
                if (
                    not rejection_reason
                    and proposed_progress_fingerprint
                    in failed_progress_by_failure.get(pending_failure_key, set())
                ):
                    rejection_reason = (
                        "PROPOSAL_NO_PROGRESS: category-specific behavior is equivalent to a candidate that already failed."
                    )
                proposal_record = {
                    "proposal": len(proposal_attempts) + 1,
                    "episode_proposal": proposal_number,
                    "owner": current_owner,
                    "failure_fingerprint": current_failure_fingerprint,
                    "failure_type": current_failure_type,
                    "strategy": strategy_id,
                    "candidate_fingerprint": proposed_code_fingerprint,
                    "progress_fingerprint": proposed_progress_fingerprint,
                    "accepted": not bool(rejection_reason),
                    "rejection_reason": rejection_reason,
                }
                proposal_attempts.append(proposal_record)
                if rejection_reason:
                    rejection_class = rejection_reason.partition(":")[0].strip() or rejection_reason
                    rejected_output_signature = (
                        pending_failure_key,
                        proposed_code_fingerprint,
                        rejection_class,
                    )
                    rejected_output_signature_counts[rejected_output_signature] = (
                        rejected_output_signature_counts.get(rejected_output_signature, 0) + 1
                    )
                    rejection = {
                        "owner": current_owner,
                        "failure_fingerprint": current_failure_fingerprint,
                        "strategy": strategy_id,
                        "reason": rejection_reason or owner_error,
                        "candidate_fingerprint": proposed_code_fingerprint,
                        "runner_consumed": False,
                    }
                    proposal_rejections.append(rejection)
                    episode_rejections.append(str(rejection["reason"]))
                    if rejected_output_signature_counts[rejected_output_signature] >= 2:
                        stop_reason = (
                            "Recovery stopped because two materially different strategy requests produced "
                            "the same unusable output for unchanged failure evidence."
                        )
                        break
                    continue

                seen_strategy_keys.add(strategy_key)
                active_plan = proposed_plan
                active_dsl = proposed_dsl
                active_code = proposed_code
                active_origin = proposed_origin
                pending_recovery_strategy = strategy_id
                pending_repair_attempt = proposed_repair_attempt
                accepted_proposal = True
                break

            if stop_reason:
                break
            if not accepted_proposal:
                stop_reason = (
                    "Recovery proposal strategy space exhausted for the latest failure; "
                    "no distinct safe executable candidate was produced."
                )
                break

        # Only a Candidate that reached Local Runner may become the final
        # artifact.  A duplicate generated by a recovery owner is deliberately
        # rejected before Runner and must not replace the last executed state.
        active_plan = last_executed_plan
        active_dsl = last_executed_dsl
        active_code = last_executed_code
        active_origin = last_executed_origin
        final_runner = (
            candidate_results[-1]
            if candidate_results
            else RunnerResult(
                success=False,
                summary=stop_reason or "No recovery proposal reached Local Runner.",
                error=stop_reason or "No recovery proposal reached Local Runner.",
                steps=["Success-first recovery stopped before a safe distinct Runner candidate was available."],
            )
        )
        if not final_runner.success:
            latest_healing_input = build_healing_input(
                requirement=instruction,
                planner_markdown=active_plan,
                action_dsl=active_dsl,
                playwright_code=active_code,
                runner=final_runner,
                repair_history=repair_history,
                immutable_manifest=immutable_manifest,
            )
        healing_outcome = classify_healing_outcome(
            runner=final_runner,
            healing_input=latest_healing_input,
            repair_history=repair_history,
            generated_code=active_code,
            action_dsl=active_dsl,
            report_path=final_runner.report_path,
            triage=latest_triage,
        )
        repair_episode = None
        if final_runner.success and latest_healing_input is not None and latest_healer is not None:
            repair_episode = build_repair_episode_export(
                healing_input=latest_healing_input,
                triage=latest_triage,
                healer=latest_healer,
                runner=final_runner,
                repair_history=repair_history,
                before_code=initial_code,
                after_code=active_code,
                action_dsl=active_dsl,
                initial_url=request.initial_url or "",
                job_id=job_id,
                case_id=case_id,
            )
            if repair_episode is not None:
                healing_outcome = healing_outcome.model_copy(
                    update={"repair_episode_id": repair_episode.episode_id}
                )
        final_state = self.get_case_state(case_id)
        saved_final_state = self._update_case(
            final_state,
            stage="runner_passed" if final_runner.success else healing_outcome.status.lower(),
            message=healing_outcome.summary,
            immutable_manifest=immutable_manifest,
            repair_history=[item.model_dump(mode="json", by_alias=True, exclude_none=True) for item in repair_history],
            terminal_status=healing_outcome.status,
            public_outcome=healing_outcome.model_dump(mode="json", by_alias=True, exclude_none=True),
            repair_episodes=(
                [*final_state.repair_episodes, repair_episode]
                if repair_episode is not None
                else final_state.repair_episodes
            ),
            verified_action_dsl=active_dsl if final_runner.success else final_state.verified_action_dsl,
            verified_generated_code=active_code if final_runner.success else final_state.verified_generated_code,
        )
        return {
            "runner": candidate_results[0] if candidate_results else final_runner,
            "healer": latest_healer,
            "rerun": candidate_results[-1] if len(candidate_results) > 1 else None,
            "final_runner": final_runner,
            "triage": latest_triage,
            "healer_attempted": latest_healer is not None,
            "healing_started": latest_healing_input is not None,
            "healer_skip_reason": "",
            "planner_retry_attempted": latest_planner is not None,
            "planner_retry_success": bool(latest_planner and latest_planner.plan_markdown),
            "planner_retry_summary": _planner_retry_summary(latest_planner),
            "planner_retry_error": latest_planner.error if latest_planner else "",
            "generator_retry_attempted": latest_generator is not None,
            "generator_retry_success": bool(latest_generator and latest_generator.code),
            "generator_retry_summary": latest_generator.summary if latest_generator else "",
            "generator_retry_error": latest_generator.error if latest_generator else "",
            "auto_recovery_attempts": recovery_attempts,
            "auto_recovery_stop_reason": stop_reason,
            "proposal_attempts": proposal_attempts,
            "proposal_rejections": proposal_rejections,
            "runner_candidate_count": len(candidate_results),
            "recovery_elapsed_seconds": max(0.0, time.monotonic() - recovery_started_at),
            "repair_history": [item.model_dump(mode="json", by_alias=True, exclude_none=True) for item in repair_history],
            "healing_input": healing_input_dict(latest_healing_input) if latest_healing_input else {},
            "healing_outcome": healing_outcome.model_dump(mode="json", by_alias=True, exclude_none=True),
            "repair_episode": (
                repair_episode.model_dump(mode="json", by_alias=True, exclude_none=True)
                if repair_episode is not None
                else {}
            ),
            "immutable_manifest": immutable_manifest.model_dump(mode="json", by_alias=True, exclude_none=True),
            "harness_timeline": _merge_harness_timeline(
                saved_final_state.harness_timeline,
                (load_job_state(job_id).harness_timeline if load_job_state(job_id) else []),
            ),
            "terminal_status": healing_outcome.status,
            "verified_version": {},
            "final_plan_markdown": active_plan,
            "final_action_dsl": active_dsl,
            "final_generated_code": active_code,
            "final_code_origin": active_origin,
            "final_code_verified": bool(final_runner.success and active_code.strip()),
            "success": bool(final_runner.success),
            "candidate_count": len(candidate_results),
        }

    def _run_full_agent_item_with_legacy_closed_loop(
        self,
        *,
        request: FullAgentRunRequest,
        job_id: str,
        case_id: str,
        instruction: str,
        suite_id: str = "",
        item_id: str = "",
        item_kind: str = "case",
        route_asset_ids: list[str] | None = None,
        progress_base: float = 0.35,
        force_planner_generator: bool = False,
    ) -> dict[str, Any]:
        round_number = 0
        started_at = time.monotonic()
        repeated_failure_count = 0
        recovery_feedback = ""
        recovery_stage = "planner"
        planner_checkpoint: dict[str, Any] = {}
        strategies_by_failure: dict[str, set[str]] = {}
        while True:
            self._raise_if_cancelled(job_id)
            round_number += 1
            round_case_id = case_id if round_number == 1 else f"{case_id}__closed_loop_{round_number}"
            try:
                result = self._run_full_agent_item_once(
                    request=request,
                    job_id=job_id,
                    case_id=round_case_id,
                    instruction=instruction,
                    suite_id=suite_id,
                    item_id=item_id,
                    item_kind=item_kind,
                    route_asset_ids=route_asset_ids,
                    progress_base=progress_base,
                    force_planner_generator=force_planner_generator,
                    contract_recovery_feedback=recovery_feedback,
                    recovery_stage=recovery_stage,
                    planner_checkpoint=planner_checkpoint,
                )
            except JobCancelledError:
                raise
            except Exception as exc:
                if not request.closed_loop_required:
                    raise
                result = {
                    "final_success": False,
                    "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
                    "failure_reason": redact_sensitive_text(str(exc) or type(exc).__name__),
                }

            terminal_status = str(result.get("terminal_status") or "")
            candidate_checkpoint = _closed_loop_planner_checkpoint(result)
            if candidate_checkpoint:
                planner_checkpoint = candidate_checkpoint
            semantic_contract_gaps = [
                str(value or "").strip()
                for value in list(result.get("semantic_contract_gaps") or [])
                if str(value or "").strip()
            ]
            capture_contract_gap_only = bool(semantic_contract_gaps) and all(
                "capture_order_number" in value for value in semantic_contract_gaps
            )
            if bool(result.get("final_success")) or terminal_status in {
                "PASSED",
                "SUT_DEFECT",
                "HUMAN_BLOCKED",
            }:
                result["closed_loop_rounds"] = round_number
                return _public_closed_loop_result(result)
            if not request.closed_loop_required:
                return _public_closed_loop_result(result)

            # Provider/auth/model availability is not a page-state or code
            # strategy failure. The stage wrapper has already exhausted its
            # configured provider chain; starting a fresh Planner browser would
            # only repeat exploration while the same external dependency is
            # unavailable.
            if str(result.get("failure_category") or "") == "model_provider_unavailable":
                result["closed_loop_rounds"] = round_number
                result["closed_loop_stop_reason"] = "model_provider_failover_exhausted"
                self._update_job(
                    job_id,
                    stage="model_provider_unavailable",
                    progress=max(progress_base, 0.95),
                    message=(
                        "All configured model/provider candidates for the current stage are unavailable. "
                        "The Harness stopped this stage without restarting page exploration."
                    ),
                    level="error",
                    case_id=case_id,
                    suite_id=suite_id,
                    artifact_refs={
                        "closed_loop_required": True,
                        "closed_loop_round": round_number,
                        "closed_loop_stop_reason": "model_provider_failover_exhausted",
                        "failed_stage": str(result.get("failed_stage") or ""),
                    },
                    harness_event_data={
                        "event_type": "model_provider_failover_exhausted",
                        "attempt_number": round_number,
                        "normalized_category": "ENVIRONMENT_BLOCKED",
                        "recovery_owner": "model_provider",
                        "decision": "stop_without_page_reexploration",
                        "reason": str(result.get("failure_reason") or ""),
                        "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
                        "internal_only": True,
                    },
                )
                return _public_closed_loop_result(result)

            elapsed_seconds = max(0.0, time.monotonic() - started_at)
            failure_fingerprint = _closed_loop_failure_fingerprint(result)
            strategy_fingerprint = _closed_loop_strategy_fingerprint(result)
            seen_strategies = strategies_by_failure.setdefault(failure_fingerprint, set())
            strategy_repeated = bool(failure_fingerprint and strategy_fingerprint in seen_strategies)
            if strategy_repeated:
                repeated_failure_count += 1
            else:
                # A different implementation for the same failure is progress
                # toward convergence.  Keep it bounded by the round/time limits,
                # but do not mistake it for replaying the same failed strategy.
                repeated_failure_count = 1 if failure_fingerprint else 0
            if failure_fingerprint:
                seen_strategies.add(strategy_fingerprint)

            stop_reason = ""
            if (
                repeated_failure_count >= request.closed_loop_max_repeated_failures
                and failure_fingerprint
            ):
                stop_reason = "repeated_failure"
            elif elapsed_seconds >= request.closed_loop_max_elapsed_seconds:
                stop_reason = "elapsed_limit"
            elif round_number >= request.closed_loop_max_rounds:
                stop_reason = "round_limit"

            if stop_reason:
                blocked = _closed_loop_blocked_result(
                    result,
                    stop_reason=stop_reason,
                    round_number=round_number,
                    elapsed_seconds=elapsed_seconds,
                    repeated_failures=repeated_failure_count,
                    failure_fingerprint=failure_fingerprint,
                )
                self._update_job(
                    job_id,
                    stage=(
                        "human_blocked"
                        if blocked.get("terminal_status") == "HUMAN_BLOCKED"
                        else "closed_loop_internal_failure"
                    ),
                    progress=max(progress_base, 0.95),
                    message=str(blocked["summary"]),
                    level="warning",
                    case_id=case_id,
                    suite_id=suite_id,
                    artifact_refs={
                        "closed_loop_required": True,
                        "closed_loop_round": round_number,
                        "closed_loop_stop_reason": stop_reason,
                        "closed_loop_blocked_reason": blocked.get("closed_loop_blocked_reason"),
                        "closed_loop_elapsed_seconds": round(elapsed_seconds, 3),
                        "closed_loop_repeated_failures": repeated_failure_count,
                        "closed_loop_failure_fingerprint": failure_fingerprint,
                        "closed_loop_strategy_fingerprint": strategy_fingerprint,
                        "closed_loop_strategy_repeated": strategy_repeated,
                    },
                    harness_event_data={
                        "event_type": "bounded_recovery_exhausted",
                        "attempt_number": round_number,
                        "failure_fingerprint": failure_fingerprint,
                        "triage_category": str(
                            _closed_loop_mapping(result.get("triage")).get("category") or "unknown"
                        ),
                        "normalized_category": (
                            "TEST_DATA_REQUIRED"
                            if blocked.get("terminal_status") == "HUMAN_BLOCKED"
                            else normalized_failure_category(
                                str(_closed_loop_mapping(result.get("triage")).get("category") or "unknown")
                            )
                        ),
                        "recovery_owner": "harness",
                        "decision": (
                            "request_test_data"
                            if blocked.get("terminal_status") == "HUMAN_BLOCKED"
                            else "stop_bounded_internal_recovery"
                        ),
                        "reason": stop_reason,
                        "terminal_status": str(blocked.get("terminal_status") or "INTERNAL_AUTOMATION_FAILURE"),
                        "internal_only": blocked.get("terminal_status") != "HUMAN_BLOCKED",
                    },
                )
                return _public_closed_loop_result(blocked)

            recovery_feedback = _closed_loop_recovery_feedback(
                result,
                next_round=round_number + 1,
                failure_fingerprint=failure_fingerprint,
                strategy_fingerprint=strategy_fingerprint,
                strategy_repeated=strategy_repeated,
            )
            if capture_contract_gap_only:
                recovery_feedback = "\n".join(
                    [
                        recovery_feedback,
                        "Capture-contract recovery:",
                        "- The previous Action DSL was rejected before Runner because the current run creates a business record that is consumed later, but no reliable capture_order_number step was emitted.",
                        "- Re-observe the live create/purchase result and add exactly one capture_order_number step before the first consumer.",
                        "- It must contain non-empty contextKey, sourceType, sourceRef, and evidenceRef derived from current-run evidence; never use a guessed or pre-existing record.",
                        "- If live page/network evidence cannot prove those fields, preserve the internal failure instead of inventing data.",
                    ]
                )

            recovery_stage = _closed_loop_resume_stage(result)
            if recovery_stage == "generator" and not planner_checkpoint.get("plan_markdown"):
                recovery_stage = "planner"
            recovery_owner = _closed_loop_recovery_owner(
                result,
                strategy_repeated=strategy_repeated,
            )
            recovery_decision = (
                "resume_generator_from_planner_checkpoint"
                if recovery_stage == "generator"
                else "restart_planner_after_observation_invalidation"
            )

            self._update_job(
                job_id,
                stage="closed_loop_recovery",
                progress=max(progress_base, 0.9),
                message=(
                    f"第 {round_number} 轮自动化实现尚未通过 Runner；"
                    + (
                        "Planner 的已验证观察仍然有效，系统将从该检查点重新生成并验证实现，不会重复探索页面。"
                        if recovery_stage == "generator"
                        else "现有证据已明确使 Planner 观察失效，系统将重新探索并生成实现。"
                    )
                ),
                level="warning",
                case_id=case_id,
                suite_id=suite_id,
                artifact_refs={
                    "closed_loop_required": True,
                    "closed_loop_round": round_number,
                    "closed_loop_last_internal_status": terminal_status or "INTERNAL_AUTOMATION_FAILURE",
                    "closed_loop_elapsed_seconds": round(elapsed_seconds, 3),
                    "closed_loop_repeated_failures": repeated_failure_count,
                    "closed_loop_failure_fingerprint": failure_fingerprint,
                    "closed_loop_strategy_fingerprint": strategy_fingerprint,
                    "closed_loop_strategy_repeated": strategy_repeated,
                    "closed_loop_resume_stage": recovery_stage,
                    "closed_loop_planner_checkpoint_reused": recovery_stage == "generator",
                },
                harness_event_data={
                    "event_type": "closed_loop_recovery_started",
                    "attempt_number": round_number + 1,
                    "failure_fingerprint": failure_fingerprint,
                    "triage_category": str(
                        _closed_loop_mapping(result.get("triage")).get("category") or "unknown"
                    ),
                    "normalized_category": normalized_failure_category(
                        str(_closed_loop_mapping(result.get("triage")).get("category") or "unknown")
                    ),
                    "recovery_owner": recovery_owner,
                    "decision": recovery_decision,
                    "reason": (
                        "Equivalent implementation strategy repeated; keep the valid Planner checkpoint and switch Generator/repair strategy."
                        if strategy_repeated
                        else (
                            "The Planner checkpoint remains valid; carry Runner/Generator evidence into a different executable strategy."
                            if recovery_stage == "generator"
                            else "Triage invalidated the page observation; restart Planner with the accumulated evidence."
                        )
                    ),
                    "internal_only": True,
                },
            )
            delay = _closed_loop_retry_delay_seconds(round_number)
            if delay:
                time.sleep(delay)

    def _run_full_agent_item(
        self,
        *,
        request: FullAgentRunRequest,
        job_id: str,
        case_id: str,
        instruction: str,
        suite_id: str = "",
        item_id: str = "",
        item_kind: str = "case",
        route_asset_ids: list[str] | None = None,
        progress_base: float = 0.35,
        force_planner_generator: bool = False,
    ) -> dict[str, Any]:
        """Execute the Full Auto item once; Runner recovery is stage-local."""

        self._raise_if_cancelled(job_id)
        result = self._run_full_agent_item_once(
            request=request,
            job_id=job_id,
            case_id=case_id,
            instruction=instruction,
            suite_id=suite_id,
            item_id=item_id,
            item_kind=item_kind,
            route_asset_ids=route_asset_ids,
            progress_base=progress_base,
            force_planner_generator=force_planner_generator,
        )
        result["closed_loop_rounds"] = 1
        return _public_closed_loop_result(result)

    def _run_full_agent_item_once(
        self,
        *,
        request: FullAgentRunRequest,
        job_id: str,
        case_id: str,
        instruction: str,
        suite_id: str = "",
        item_id: str = "",
        item_kind: str = "case",
        route_asset_ids: list[str] | None = None,
        progress_base: float = 0.35,
        force_planner_generator: bool = False,
        contract_recovery_feedback: str = "",
        recovery_stage: str = "planner",
        planner_checkpoint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        provided_asset_target_text = ""
        suite = load_suite_by_id(suite_id) if suite_id else None
        if item_kind == "route" and suite_id and item_id:
            provided_asset_target_text = _suite_route_reuse_target_text(suite, item_id)
        auth_context = _suite_item_auth_context_text(
            suite,
            item_kind=item_kind,
            item_id=item_id,
            fallback_instruction=instruction,
            global_instruction=request.instruction,
        )
        effective_instruction = _instruction_with_runtime_auth_context(instruction)
        flow = (
            None
            if request.platform_ephemeral or force_planner_generator
            else self._select_route_asset_flow(
                instruction=effective_instruction,
                goal_instruction=request.instruction,
                initial_url=request.initial_url,
                auth_instruction=auth_context,
                route_asset_ids=route_asset_ids or None,
                match_limit=request.route_asset_match_limit,
                direct_reuse_min_score=request.direct_reuse_min_score,
                direct_for_provided_assets=item_kind in {"route", "direct_case"},
                provided_asset_target_text=provided_asset_target_text,
            )
        )
        disabled_asset_ids: set[str] = set()
        if flow and self._route_asset_live_validation_enabled(request):
            validation = self._validate_route_asset_chain_live(
                route_asset_ids=list(flow.get("asset_ids") or []),
                initial_url=request.initial_url,
                browser_headless=request.browser_headless,
                job_id=job_id,
            )
            if not validation.get("valid"):
                failed_asset_id = str(validation.get("failed_asset_id") or "")
                disabled_asset_ids.update([failed_asset_id] if failed_asset_id else list(flow.get("expanded_asset_ids") or []))
                self._update_job(
                    job_id,
                    stage="route_assets",
                    progress=progress_base + 0.02,
                    message=(
                        "全局节点复用前校验失败，已本轮禁用相关节点并改走 Planner/Generator。"
                        f"失败节点：{failed_asset_id or 'unknown'}；原因：{validation.get('reason') or 'validation failed'}"
                    ),
                    level="warning",
                    case_id=case_id,
                    suite_id=suite_id,
                    artifact_refs={
                        "route_asset_validation_failed_asset_id": failed_asset_id,
                        "route_asset_validation_failure_reason": str(validation.get("reason") or ""),
                    },
                )
                flow = self._select_route_asset_flow(
                    instruction=effective_instruction,
                    goal_instruction=request.instruction,
                    initial_url=request.initial_url,
                    auth_instruction=auth_context,
                    route_asset_ids=route_asset_ids or None,
                    match_limit=request.route_asset_match_limit,
                    direct_reuse_min_score=request.direct_reuse_min_score,
                    direct_for_provided_assets=item_kind in {"route", "direct_case"},
                    provided_asset_target_text=provided_asset_target_text,
                    excluded_asset_ids=disabled_asset_ids,
                )
        if flow:
            self._apply_route_asset_flow_to_case(
                case_id=case_id,
                instruction=instruction,
                initial_url=request.initial_url,
                request=request,
                flow=flow,
                suite_id=suite_id,
                suite_item_id=item_id,
            )
            self._update_job(
                job_id,
                stage="route_assets",
                progress=progress_base,
                message=(
                    f"已为{_full_agent_kind_zh(item_kind)} {item_id or case_id} 匹配全局节点："
                    f"{' -> '.join(flow.get('expanded_asset_ids') or flow.get('asset_ids') or [])}；"
                    f"覆盖评分={float(flow.get('coverage_score') or 0.0):.2f}。"
                ),
                case_id=case_id,
                suite_id=suite_id,
                artifact_refs={"route_asset_ids": flow.get("asset_ids") or []},
            )

        planner: PlannerRunResult | None = None
        generator: GeneratedTestResult | None = None
        planner_stage_recovery_attempts: list[dict[str, Any]] = []
        generator_stage_recovery_attempts: list[dict[str, Any]] = []
        plan_markdown = str(flow.get("plan_markdown") or "") if flow else ""
        action_dsl = str(flow.get("setup_action_dsl") or "") if flow else ""
        generated_code = str(flow.get("generated_code") or "") if flow else ""
        pre_runner_recovery_context = ""
        pre_runner_failure_type = ""
        execution_path = "route_asset_direct_runner" if flow and flow.get("can_run_direct") else "planner_generator_runner"
        reuse_role = _reuse_role_for_flow(flow)
        flow_asset_ids = list(flow.get("asset_ids") or []) if flow else []
        expanded_flow_asset_ids = list(flow.get("expanded_asset_ids") or []) if flow else []
        nearest_parent_asset_id = expanded_flow_asset_ids[-1] if expanded_flow_asset_ids else ""
        setup_context = str(flow.get("prepared_context") or "") if flow else ""
        setup_action_dsl = str(flow.get("setup_action_dsl") or "") if flow else ""
        platform_prerequisite = build_platform_prerequisite_bundle(request.generation_context)
        platform_parent_setup_version_id = ""
        platform_parent_setup_step_count = 0
        if platform_prerequisite.prepared_context and not flow:
            setup_context = platform_prerequisite.prepared_context
            candidate_parent_setup = platform_prerequisite.setup_action_dsl
            if candidate_parent_setup:
                candidate_parent_setup, parent_auth_note = _filter_setup_action_dsl_for_auth_context(
                    candidate_parent_setup,
                    auth_context or effective_instruction,
                )
                if parent_auth_note:
                    setup_context = "\n".join(
                        [
                            setup_context,
                            "The executable parent prefix was not replayed because its authentication contract conflicts with the target case.",
                            parent_auth_note,
                            "Keep the parent definition as route evidence and rediscover the compatible authentication prefix live.",
                        ]
                    )
            if candidate_parent_setup:
                setup_action_dsl = candidate_parent_setup
                platform_parent_setup_version_id = platform_prerequisite.setup_parent_version_id
                platform_parent_setup_step_count = platform_prerequisite.setup_step_count
                reuse_role = "platform_direct_parent_executable_setup"
            else:
                reuse_role = "platform_direct_parent_route_blueprint"
            self._update_job(
                job_id,
                stage="generation_context",
                progress=progress_base + 0.01,
                message=(
                    "Platform direct-parent prerequisite prepared: "
                    + (
                        f"replaying {platform_parent_setup_step_count} deterministic route steps before target-tail exploration."
                        if setup_action_dsl
                        else "using the pinned parent definition as a compact route blueprint; no safe executable prefix was proven."
                    )
                ),
                case_id=case_id,
                suite_id=suite_id,
                artifact_refs={
                    "platform_parent_version_ids": list(platform_prerequisite.parent_version_ids),
                    "platform_parent_setup_version_id": platform_parent_setup_version_id,
                    "platform_parent_setup_step_count": platform_parent_setup_step_count,
                    "platform_parent_setup_executable": bool(setup_action_dsl),
                    "platform_parent_extraction_note": platform_prerequisite.extraction_note,
                },
                harness_event_data={
                    "event_type": "platform_parent_prerequisite_prepared",
                    "attempt_number": 1,
                    "recovery_owner": "planner_generator",
                    "decision": "replay_parent_setup_then_explore_tail" if setup_action_dsl else "use_parent_route_blueprint",
                    "reason": platform_prerequisite.extraction_note,
                    "internal_only": True,
                },
            )
        setup_reexplore_instruction = _setup_reexplore_instruction(
            instruction=instruction,
            auth_context=auth_context,
            setup_action_dsl=setup_action_dsl,
        )
        generator_setup_action_dsl = setup_action_dsl
        generator_setup_context = setup_context
        reusable_planner_checkpoint = dict(planner_checkpoint or {})

        if flow and flow.get("can_run_direct"):
            self._update_job(
                job_id,
                stage="full_agent",
                progress=progress_base + 0.03,
                message=(
                    f"全局节点链已覆盖{_full_agent_kind_zh(item_kind)} {item_id or case_id}；"
                    "已跳过 Planner 和 Generator，Runner 会从头执行完整 Playwright 代码。"
                ),
                case_id=case_id,
                suite_id=suite_id,
            )
        else:
            checkpoint_plan = str(reusable_planner_checkpoint.get("plan_markdown") or "").strip()
            if recovery_stage == "generator" and checkpoint_plan:
                planner = PlannerRunResult(
                    success=bool(reusable_planner_checkpoint.get("success", True)),
                    plan_markdown=checkpoint_plan,
                    steps=["Harness reused the last successful Planner observation checkpoint."],
                    connected=False,
                    tool_names=[],
                    planner_live_observed=bool(
                        reusable_planner_checkpoint.get("planner_live_observed", True)
                    ),
                    planner_recovery_used=bool(
                        reusable_planner_checkpoint.get("planner_recovery_used", False)
                    ),
                    setup_reexplore_used=bool(
                        reusable_planner_checkpoint.get("setup_reexplore_used", False)
                    ),
                    confidence=str(reusable_planner_checkpoint.get("confidence") or "recovered"),
                )
                self._update_job(
                    job_id,
                    stage="planner_checkpoint",
                    progress=min(0.5, progress_base + 0.08),
                    message=(
                        "Planner 已成功到达并观察目标页面；本轮复用该检查点，"
                        "直接从 Generator 恢复，不重新启动浏览器探索。"
                    ),
                    case_id=case_id,
                    suite_id=suite_id,
                    artifact_refs={
                        "planner_checkpoint_reused": True,
                        "recovery_stage": "generator",
                    },
                    harness_event_data={
                        "event_type": "planner_checkpoint_reused",
                        "attempt_number": 1,
                        "recovery_owner": "generator",
                        "decision": "skip_redundant_planner_exploration",
                        "reason": "The prior Planner plan remains available and triage did not invalidate its live page observation.",
                        "internal_only": True,
                    },
                )
            else:
                planner = self.run_planner(
                    PlannerRequest(
                        instruction=effective_instruction,
                        initial_url=request.initial_url,
                        llm_provider=request.llm_provider,
                        llm_model=request.llm_model,
                        case_id=case_id,
                        suite_id=suite_id,
                        suite_item_id=item_id,
                        platform_project_id=request.platform_project_id,
                        platform_suite_id=suite_id or request.platform_suite_id,
                        platform_case_id=item_id or request.platform_case_id,
                        browser_headless=request.browser_headless,
                        explorer_enabled=request.planner_explorer_enabled,
                        prepared_case_context=setup_context,
                        setup_action_dsl=setup_action_dsl,
                        setup_reexplore_instruction=setup_reexplore_instruction,
                        revision_feedback=contract_recovery_feedback,
                        resolve_route_assets=not request.platform_ephemeral,
                        allow_recovery_without_assets=True,
                        allow_setup_failure_reexplore=True,
                        allow_planner_recovery_fallback=request.allow_planner_recovery_fallback,
                        max_permission_mode=request.max_permission_mode,
                        allow_security_challenges=request.allow_security_challenges,
                        generation_context=request.generation_context,
                    ),
                    job_id=job_id,
                )
            if not planner.plan_markdown:
                reason = planner.error or f"Planner did not produce a plan for {item_kind} {item_id or case_id}."
                model_provider_failure = is_model_provider_failure_text(reason)
                self._update_job(
                    job_id,
                    stage="planner",
                    progress=min(0.95, progress_base + 0.08),
                    message=f"全自动流程在 {item_kind} {item_id or case_id} 的 Planner 阶段失败：{reason}",
                    level="error",
                    error=reason,
                    case_id=case_id,
                    suite_id=suite_id,
                    artifact_refs={
                        "failed_item_kind": item_kind,
                        "failed_item_id": item_id or case_id,
                        "failed_stage": "Planner",
                        "failure_reason": reason,
                    },
                )
                if suite_id and item_kind == "route":
                    update_route_fragment(suite_id=suite_id, route_id=item_id, status="failed", last_error=reason)
                elif suite_id and item_kind == "draft":
                    update_draft_status(suite_id=suite_id, draft_id=item_id, status="failed", last_error=reason)
                failed_item = _full_agent_stage_failure_item(
                    item_kind=item_kind,
                    item_id=item_id,
                    case_id=case_id,
                    instruction=instruction,
                    execution_path=execution_path,
                    reuse_role=reuse_role,
                    route_asset_ids=flow_asset_ids,
                    nearest_parent_asset_id=nearest_parent_asset_id,
                    coverage_score=float(flow.get("coverage_score") or 0.0) if flow else 0.0,
                    planner=planner,
                    failed_stage="Planner",
                    reason=reason,
                    setup_action_dsl=setup_action_dsl,
                    cumulative_action_dsl=setup_action_dsl,
                    planner_stage_recovery_attempts=planner_stage_recovery_attempts,
                    generator_stage_recovery_attempts=generator_stage_recovery_attempts,
                    failure_category="model_provider_unavailable" if model_provider_failure else "planner_stage_failure",
                    terminal_status="INTERNAL_AUTOMATION_FAILURE",
                    generated_code=_render_action_dsl_code(
                        action_dsl=setup_action_dsl,
                        instruction=effective_instruction,
                        initial_url=request.initial_url,
                    ),
                )
                return _with_planner_checkpoint(failed_item, planner)
            # Platform cases first let Planner observe the live target without
            # injecting any persisted login flow. Only after Planner confirms
            # that authentication/navigation is part of this same-origin route
            # may Generator receive a global node as a read-only setup prefix.
            if (
                request.platform_ephemeral
                and not planner.setup_reexplore_used
                and not request.generation_context.target_case_in_graph
            ):
                planner_requires_login = bool(
                    "login_with_fields" in planner.plan_markdown.lower()
                    or _text_mentions_login_or_security(planner.plan_markdown)
                )
                confirmed_auth_context = (
                    effective_instruction.replace(
                        "platform_auth_required=conditional",
                        "platform_auth_required=planner_observed",
                    )
                    if planner_requires_login
                    else planner.plan_markdown
                )
                platform_flow = self._select_route_asset_flow(
                    instruction="\n\n".join(
                        part for part in (instruction.strip(), planner.plan_markdown.strip()) if part
                    ),
                    goal_instruction=instruction,
                    initial_url=request.initial_url,
                    auth_instruction=confirmed_auth_context,
                    match_limit=request.route_asset_match_limit,
                    direct_reuse_min_score=request.direct_reuse_min_score,
                    allow_same_origin=True,
                    require_explicit_auth=True,
                    allow_unhealthy=True,
                    allow_incompatible_auth_tail=True,
                )
                if (
                    platform_flow
                    and planner_requires_login
                    and not _action_dsl_requires_login(str(platform_flow.get("setup_action_dsl") or ""))
                ):
                    rejected_asset_ids = list(platform_flow.get("asset_ids") or [])
                    self._update_job(
                        job_id,
                        stage="route_assets",
                        progress=min(0.5, progress_base + 0.1),
                        message=(
                            "Planner 已确认当前流程必须先完成认证，但匹配到的同源全局节点仅包含登录后导航尾部；"
                            "本次拒绝将该尾部前置给 Generator，由 Generator 从初始登录页生成完整路径。"
                        ),
                        level="warning",
                        case_id=case_id,
                        suite_id=suite_id,
                        artifact_refs={
                            "route_asset_ids": rejected_asset_ids,
                            "route_asset_reuse_mode": "platform_same_origin_read_only_rejected",
                            "route_asset_auth_tail_adapted": bool(platform_flow.get("auth_tail_adapted")),
                            "route_asset_reuse_rejected_reason": "planner_auth_requires_complete_login_path",
                        },
                    )
                    platform_flow = {}
                if platform_flow:
                    flow = {**platform_flow, "can_run_direct": False}
                    flow_asset_ids = list(flow.get("asset_ids") or [])
                    expanded_flow_asset_ids = list(flow.get("expanded_asset_ids") or [])
                    nearest_parent_asset_id = expanded_flow_asset_ids[-1] if expanded_flow_asset_ids else ""
                    setup_context = str(flow.get("prepared_context") or "")
                    setup_action_dsl = str(flow.get("setup_action_dsl") or "")
                    setup_reexplore_instruction = _setup_reexplore_instruction(
                        instruction=instruction,
                        auth_context=auth_context,
                        setup_action_dsl=setup_action_dsl,
                    )
                    reuse_role = "platform_same_origin_read_only_setup"
                    self._update_job(
                        job_id,
                        stage="route_assets",
                        progress=min(0.5, progress_base + 0.1),
                        message=(
                            "Planner 已确认当前同源路由需要登录/导航；Generator 将只读复用严格同源全局节点，"
                            "不会修改节点健康度、使用次数或资产内容。"
                        ),
                        case_id=case_id,
                        suite_id=suite_id,
                        artifact_refs={
                            "route_asset_ids": flow_asset_ids,
                            "route_asset_reuse_mode": "platform_same_origin_read_only",
                            "route_asset_auth_tail_adapted": bool(flow.get("auth_tail_adapted")),
                        },
                    )

            generator_setup_action_dsl = "" if planner.setup_reexplore_used else setup_action_dsl
            generator_setup_context = "" if planner.setup_reexplore_used else setup_context
            generator_instruction = (
                setup_reexplore_instruction
                if planner.setup_reexplore_used and setup_reexplore_instruction
                else effective_instruction
            )
            verified_login_path = bool(
                _action_dsl_requires_login(generator_setup_action_dsl)
                and planner.planner_live_observed
                and not planner.planner_recovery_used
            )
            platform_live_exploration_ready = bool(
                request.platform_ephemeral
                and planner.planner_live_observed
                and not planner.planner_recovery_used
            )
            generator_approved_plan = planner.plan_markdown
            if recovery_stage == "generator" and contract_recovery_feedback.strip():
                generator_approved_plan = "\n\n".join(
                    [
                        planner.plan_markdown.strip(),
                        "## Harness stage-local recovery evidence\n"
                        + contract_recovery_feedback.strip(),
                    ]
                )
            generator_verify_with_runner = False
            generator = self.run_generator(
                GeneratorRequest(
                    instruction=generator_instruction,
                    initial_url=request.initial_url,
                    llm_provider=request.llm_provider,
                    llm_model=request.llm_model,
                    case_id=case_id,
                    suite_id=suite_id,
                    suite_item_id=item_id,
                    platform_project_id=request.platform_project_id,
                    platform_suite_id=suite_id or request.platform_suite_id,
                    platform_case_id=item_id or request.platform_case_id,
                    platform_scenario_id=request.platform_scenario_id,
                    platform_writeback_case_id=request.platform_writeback_case_id,
                    platform_writeback_enabled=request.platform_writeback_enabled,
                    approved_plan=generator_approved_plan,
                    verify_with_runner=generator_verify_with_runner,
                    browser_headless=request.browser_headless,
                    setup_action_dsl=generator_setup_action_dsl,
                    setup_context=generator_setup_context,
                    resolve_route_assets=(
                        not request.platform_ephemeral and not planner.setup_reexplore_used
                    ),
                    generation_context=request.generation_context,
                ),
                job_id=job_id,
            )
            if (
                not generator.code
                and request.auto_heal
                and not is_model_provider_failure_text(generator.error or generator.summary or "")
            ):
                # A valid DSL is enough to render deterministic code even when
                # the model wrapper reported a non-code validation/live-check error.
                if generator.action_dsl.strip():
                    try:
                        generated_code = _render_action_dsl_code(
                            action_dsl=generator.action_dsl,
                            instruction=effective_instruction,
                            initial_url=request.initial_url,
                        )
                    except (TypeError, ValueError) as exc:
                        generator_stage_recovery_attempts.append(
                            {"cycle": 1, "error": f"Action DSL render failed: {exc}", "success": False}
                        )
                    else:
                        generator = generator.model_copy(
                            update={
                                "code": generated_code,
                                "summary": "Generator code was deterministically rendered from its valid Action DSL.",
                            }
                        )
                        generator_stage_recovery_attempts.append(
                            {"cycle": 1, "source": "action_dsl", "success": True}
                        )
            if not generator.code and not is_model_provider_failure_text(
                generator.error or generator.summary or ""
            ):
                pre_runner_recovery_context = (
                    generator.error
                    or generator.summary
                    or f"Generator did not produce Playwright code for {item_kind} {item_id or case_id}."
                )
                pre_runner_failure_type = "GENERATED_SPEC_INVALID"
                generator_stage_recovery_attempts.append(
                    {
                        "cycle": 1,
                        "stage": "proposal_gate",
                        "success": False,
                        "error": pre_runner_recovery_context,
                        "runner_consumed": False,
                    }
                )
            if not generator.code and is_model_provider_failure_text(
                generator.error or generator.summary or ""
            ):
                reason = generator.error or f"Generator did not produce Playwright code for {item_kind} {item_id or case_id}."
                model_provider_failure = is_model_provider_failure_text(reason)
                self._update_job(
                    job_id,
                    stage="generator",
                    progress=min(0.95, progress_base + 0.12),
                    message=f"全自动流程在 {item_kind} {item_id or case_id} 的 Generator 阶段失败：{reason}",
                    level="error",
                    error=reason,
                    case_id=case_id,
                    suite_id=suite_id,
                    artifact_refs={
                        "failed_item_kind": item_kind,
                        "failed_item_id": item_id or case_id,
                        "failed_stage": "Generator",
                        "failure_reason": reason,
                    },
                )
                if suite_id and item_kind == "route":
                    update_route_fragment(
                        suite_id=suite_id,
                        route_id=item_id,
                        status="failed",
                        plan_markdown=planner.plan_markdown,
                        action_dsl=generator.action_dsl,
                        generated_code=generator.code,
                        generated_code_origin="generator",
                        last_error=reason,
                    )
                elif suite_id and item_kind == "draft":
                    update_draft_status(
                        suite_id=suite_id,
                        draft_id=item_id,
                        status="failed",
                        plan_markdown=planner.plan_markdown,
                        action_dsl=generator.action_dsl,
                        generated_code=generator.code,
                        generated_code_origin="generator",
                        last_error=reason,
                    )
                failed_item = _full_agent_stage_failure_item(
                    item_kind=item_kind,
                    item_id=item_id,
                    case_id=case_id,
                    instruction=instruction,
                    execution_path=execution_path,
                    reuse_role=reuse_role,
                    route_asset_ids=flow_asset_ids,
                    nearest_parent_asset_id=nearest_parent_asset_id,
                    coverage_score=float(flow.get("coverage_score") or 0.0) if flow else 0.0,
                    planner=planner,
                    generator=generator,
                    failed_stage="Generator",
                    reason=reason,
                    plan_markdown=planner.plan_markdown,
                    action_dsl=generator.action_dsl,
                    setup_action_dsl=setup_action_dsl,
                    cumulative_action_dsl=setup_action_dsl,
                    planner_stage_recovery_attempts=planner_stage_recovery_attempts,
                    generator_stage_recovery_attempts=generator_stage_recovery_attempts,
                    generated_code=generator.code,
                    failure_category="model_provider_unavailable" if model_provider_failure else "generator_stage_failure",
                    terminal_status="INTERNAL_AUTOMATION_FAILURE",
                )
                return _with_planner_checkpoint(failed_item, planner)
            plan_markdown = planner.plan_markdown
            action_dsl = generator.action_dsl
            generated_code = generator.code

        semantic_contract_gaps = (
            _single_case_action_contract_gaps(instruction, action_dsl)
            if item_kind == "case" and not suite_id
            else []
        )
        if semantic_contract_gaps:
            pre_runner_recovery_context = (
                "Generator proposal failed the deterministic business-coverage gate before Runner. "
                "The next proposal must restore every missing Requirement action without weakening immutable expectations.\n"
                + "\n".join(f"- {gap}" for gap in semantic_contract_gaps)
            )
            pre_runner_failure_type = "BUSINESS_COVERAGE_GAP"
            generator_stage_recovery_attempts.append(
                {
                    "cycle": len(generator_stage_recovery_attempts) + 1,
                    "stage": "business_coverage_gate",
                    "success": False,
                    "semantic_contract_gaps": semantic_contract_gaps,
                    "runner_consumed": False,
                }
            )
        # Historical fail-fast reporting is retained for compatibility only if
        # no recoverable proposal evidence was constructed. Success-first Full
        # Auto always constructs that evidence above and enters the unified loop.
        if semantic_contract_gaps and not pre_runner_recovery_context:
            gap_text = "、".join(semantic_contract_gaps)
            reason = (
                "用例业务动作覆盖校验失败：当前描述要求继续执行的业务动作未全部进入最终 Action DSL，"
                f"缺少：{gap_text}。为避免只执行前半段并错误判定通过，本次不会进入 Runner。"
            )
            if "本次业务对象捕获证据" in gap_text:
                reason += (
                    "该流程依赖本次运行刚创建的业务记录；请让 Planner 提供 capture_order_number 的可靠来源，"
                    "包括 sourceType、sourceRef 和 evidenceRef，禁止使用空值或猜测的旧记录。"
                )
            self._update_job(
                job_id,
                stage="generator",
                progress=min(0.95, progress_base + 0.14),
                message=reason,
                level="error",
                case_id=case_id,
                suite_id=suite_id,
                artifact_refs={
                    "failed_stage": "Generator",
                    "failure_category": "case_definition_validation_failed",
                    "semantic_contract_gaps": semantic_contract_gaps,
                },
            )
            failed_item = _full_agent_stage_failure_item(
                item_kind=item_kind,
                item_id=item_id,
                case_id=case_id,
                instruction=instruction,
                execution_path=execution_path,
                reuse_role=reuse_role,
                route_asset_ids=flow_asset_ids,
                nearest_parent_asset_id=nearest_parent_asset_id,
                coverage_score=float(flow.get("coverage_score") or 0.0) if flow else 0.0,
                planner=planner,
                generator=generator,
                failed_stage="Generator",
                reason=reason,
                plan_markdown=plan_markdown,
                action_dsl=action_dsl,
                setup_action_dsl=setup_action_dsl,
                cumulative_action_dsl=action_dsl,
                generated_code=generated_code,
                semantic_contract_gaps=semantic_contract_gaps,
                planner_stage_recovery_attempts=planner_stage_recovery_attempts,
                generator_stage_recovery_attempts=generator_stage_recovery_attempts,
            )
            failed_item.update(
                {
                    "terminal_status": "CASE_DEFINITION_VALIDATION_FAILED",
                    "failure_category": "case_definition_validation_failed",
                    "summary": "用例业务动作覆盖不完整，Runner 未启动。",
                    "report_steps": _action_dsl_report_steps(action_dsl),
                    "execution_audit": {
                        "planner_markdown": plan_markdown,
                        "action_dsl": action_dsl,
                        "generated_code": generated_code,
                        "semantic_contract_gaps": semantic_contract_gaps,
                        "report_steps": _action_dsl_report_steps(action_dsl),
                    },
                }
            )
            return _with_planner_checkpoint(failed_item, planner)

        run_bundle = self._run_full_agent_runner_with_heal(
            request=request,
            job_id=job_id,
            case_id=case_id,
            instruction=instruction,
            generated_code=generated_code,
            plan_markdown=plan_markdown,
            action_dsl=action_dsl,
            suite_id=suite_id,
            suite_item_id=item_id,
            setup_action_dsl=generator_setup_action_dsl,
            setup_context=generator_setup_context,
            initial_proposal_failure=pre_runner_recovery_context,
            initial_failure_type=pre_runner_failure_type or "GENERATED_SPEC_INVALID",
            enforce_recovery_semantic_contract=bool(semantic_contract_gaps),
        )
        if semantic_contract_gaps:
            self._update_job(
                job_id,
                stage="generator_recovery" if run_bundle.get("success") else "generator_recovery_exhausted",
                progress=min(0.95, progress_base + 0.14),
                message=(
                    "Generator business-coverage gap recovered before Runner."
                    if run_bundle.get("success")
                    else "Generator business-coverage recovery exhausted without a safe complete candidate."
                ),
                level="info" if run_bundle.get("success") else "error",
                case_id=case_id,
                suite_id=suite_id,
                artifact_refs={
                    "failed_stage": "" if run_bundle.get("success") else "Generator",
                    "failure_category": (
                        "generator_coverage_recovered"
                        if run_bundle.get("success")
                        else "case_definition_validation_failed"
                    ),
                    "semantic_contract_gaps": semantic_contract_gaps,
                    "proposal_attempt_count": len(run_bundle.get("proposal_attempts") or []),
                    "runner_candidate_count": int(run_bundle.get("runner_candidate_count") or 0),
                },
            )
        final_runner: RunnerResult = run_bundle["final_runner"]
        plan_markdown = str(run_bundle.get("final_plan_markdown") or plan_markdown)
        action_dsl = str(run_bundle.get("final_action_dsl") or action_dsl)
        generated_code = str(run_bundle.get("final_generated_code") or generated_code)
        final_code_origin = str(run_bundle.get("final_code_origin") or "")
        run_dir = str(Path(final_runner.report_path).parent) if final_runner.report_path else ""
        runner_failure_reason = "" if final_runner.success else _failure_context_from_runner(final_runner, run_dir=run_dir)
        final_triage = run_bundle.get("triage")
        if (
            runner_failure_reason
            and final_triage is not None
            and getattr(final_triage, "category", "") == "post_login_intermediate_state"
        ):
            runner_failure_reason = (
                "登录已经进入门户/租户/工作区选择中间态，但自动化在选择目标入口之前错误等待 URL 离开登录页；"
                "Generator/Healer 未能补上目标选择步骤，因此停止继续重复同一 URL 断言。"
            )
        if runner_failure_reason:
            self._update_job(
                job_id,
                stage="runner",
                progress=min(0.95, progress_base + 0.18),
                message=f"全自动流程在 {item_kind} {item_id or case_id} 的 Runner 阶段失败：{runner_failure_reason}",
                level="error",
                error=runner_failure_reason,
                case_id=case_id,
                suite_id=suite_id,
                artifact_refs={
                    "failed_item_kind": item_kind,
                    "failed_item_id": item_id or case_id,
                    "failed_stage": "Runner",
                    "failure_reason": runner_failure_reason,
                },
            )
        promoted_asset_id = ""
        if suite_id and item_kind == "route":
            updated_suite = update_route_fragment(
                suite_id=suite_id,
                route_id=item_id,
                status="runner_passed" if final_runner.success else "failed",
                plan_markdown=plan_markdown,
                action_dsl=action_dsl,
                generated_code=generated_code,
                generated_code_origin=final_code_origin,
                runner_run_dir=run_dir,
                last_error="" if final_runner.success else final_runner.error or final_runner.summary,
            )
            if final_runner.success and updated_suite and not request.platform_ephemeral:
                route = next((candidate for candidate in updated_suite.route_fragments if candidate.route_id == item_id), None)
                if route:
                    promoted = promote_route_fragment_to_asset(updated_suite, route, initial_url=request.initial_url)
                    if promoted:
                        promoted_asset_id = promoted.asset_id
        elif suite_id and item_kind == "draft":
            update_draft_status(
                suite_id=suite_id,
                draft_id=item_id,
                status="runner_passed" if final_runner.success else "failed",
                verified_case_id=case_id if final_runner.success else "",
                runner_run_dir=run_dir,
                last_error="" if final_runner.success else final_runner.error or final_runner.summary,
                plan_markdown=plan_markdown,
                action_dsl=action_dsl,
                generated_code=generated_code,
                generated_code_origin=final_code_origin,
            )

        context_data_flow = _context_data_flow_from_dsl(action_dsl)
        execution_audit = {
            "planner_markdown": plan_markdown,
            "action_dsl": action_dsl,
            "generated_code": generated_code,
            "final_code_origin": final_code_origin,
            "context_data_flow": context_data_flow,
            "report_steps": _action_dsl_report_steps(action_dsl),
            "healing_input": dict(run_bundle.get("healing_input") or {}),
            "repair_history": list(run_bundle.get("repair_history") or []),
            "proposal_attempts": list(run_bundle.get("proposal_attempts") or []),
            "proposal_rejections": list(run_bundle.get("proposal_rejections") or []),
            "runner_candidate_count": int(run_bundle.get("runner_candidate_count") or 0),
            "recovery_elapsed_seconds": float(run_bundle.get("recovery_elapsed_seconds") or 0.0),
            "platform_parent_version_ids": list(platform_prerequisite.parent_version_ids),
            "platform_parent_setup_version_id": platform_parent_setup_version_id,
            "platform_parent_setup_step_count": platform_parent_setup_step_count,
        }
        completed_item = {
            "kind": item_kind,
            "item_id": item_id,
            "case_id": case_id,
            "instruction": instruction,
            "execution_path": execution_path,
            "reuse_role": reuse_role,
            "route_asset_ids": flow_asset_ids,
            "nearest_parent_asset_id": nearest_parent_asset_id,
            "platform_parent_version_ids": list(platform_prerequisite.parent_version_ids),
            "platform_parent_setup_version_id": platform_parent_setup_version_id,
            "platform_parent_setup_step_count": platform_parent_setup_step_count,
            "coverage_score": float(flow.get("coverage_score") or 0.0) if flow else 0.0,
            "planner_success": planner.success if planner else None,
            "planner_recovery_used": _planner_recovery_used(planner),
            "planner_retry_attempted": bool(run_bundle.get("planner_retry_attempted")),
            "planner_retry_success": run_bundle.get("planner_retry_success"),
            "planner_retry_summary": str(run_bundle.get("planner_retry_summary") or ""),
            "planner_retry_error": str(run_bundle.get("planner_retry_error") or ""),
            "generator_success": generator.success if generator else None,
            "generator_summary": generator.summary if generator else "",
            "generator_error": generator.error if generator else "",
            "generator_retry_attempted": bool(run_bundle.get("generator_retry_attempted")),
            "generator_retry_success": run_bundle.get("generator_retry_success"),
            "generator_retry_summary": str(run_bundle.get("generator_retry_summary") or ""),
            "generator_retry_error": str(run_bundle.get("generator_retry_error") or ""),
            "planner_stage_recovery_attempts": planner_stage_recovery_attempts,
            "generator_stage_recovery_attempts": generator_stage_recovery_attempts,
            "semantic_contract_gaps": semantic_contract_gaps,
            "auto_recovery_attempts": list(run_bundle.get("auto_recovery_attempts") or []),
            "auto_recovery_stop_reason": str(run_bundle.get("auto_recovery_stop_reason") or ""),
            "proposal_attempts": list(run_bundle.get("proposal_attempts") or []),
            "proposal_rejections": list(run_bundle.get("proposal_rejections") or []),
            "runner_candidate_count": int(run_bundle.get("runner_candidate_count") or 0),
            "recovery_elapsed_seconds": float(run_bundle.get("recovery_elapsed_seconds") or 0.0),
            "repair_history": list(run_bundle.get("repair_history") or []),
            "healing_input": dict(run_bundle.get("healing_input") or {}),
            "healing_started": bool(run_bundle.get("healing_started")),
            "healing_outcome": dict(run_bundle.get("healing_outcome") or {}),
            "terminal_status": str(run_bundle.get("terminal_status") or ""),
            "verified_version": dict(run_bundle.get("verified_version") or {}),
            "runner_success": run_bundle["runner"].success,
            "healer_success": run_bundle["healer"].success if run_bundle["healer"] else None,
            "healer_attempted": bool(run_bundle.get("healer_attempted")),
            "healer_skip_reason": str(run_bundle.get("healer_skip_reason") or ""),
            "triage": run_bundle["triage"].model_dump() if run_bundle.get("triage") else {},
            "rerun_success": run_bundle["rerun"].success if run_bundle["rerun"] else None,
            "final_success": bool(final_runner.success),
            "failed_stage": "" if final_runner.success else "Runner",
            "failure_reason": runner_failure_reason,
            "report_path": final_runner.report_path,
            "runner_summary": final_runner.summary,
            "promoted_asset_id": promoted_asset_id,
            "plan_markdown": plan_markdown,
            "action_dsl": action_dsl,
            "generated_code": generated_code,
            "context_data_flow": context_data_flow,
            "report_steps": _action_dsl_report_steps(action_dsl),
            "execution_audit": execution_audit,
            "final_code_origin": final_code_origin,
            "final_code_verified": bool(run_bundle.get("final_code_verified")),
            "setup_action_dsl_step_count": _action_dsl_step_count(setup_action_dsl),
            "pipeline_segment_action_dsl_step_count": _action_dsl_step_count(action_dsl),
            "cumulative_action_dsl_step_count": _action_dsl_step_count(action_dsl),
        }
        return _with_planner_checkpoint(completed_item, planner)

    def _run_full_agent_suite_pipeline(
        self,
        *,
        request: FullAgentRunRequest,
        job_id: str,
        suite: TestSuiteDraft,
        requested_case_id: str,
        architect_success: bool | None,
    ) -> dict[str, Any]:
        runnable_items = self._full_agent_runnable_items(suite, request=request)
        if not runnable_items:
            raise ValueError("Architect did not produce any safe automatable route or draft item.")

        def fallback_to_independent_items(reason: str) -> dict[str, Any]:
            """Keep Auto self-sufficient when a cumulative pipeline stage is unavailable."""

            fallback_reason = f"Pipeline stage failure: {reason}"
            fallback_items: list[dict[str, Any]] = []
            for fallback_index, candidate in enumerate(runnable_items, start=1):
                latest = load_suite_by_id(suite.suite_id) or suite
                candidate_kind = str(candidate["kind"])
                candidate_id = str(candidate["item_id"])
                candidate_instruction = str(candidate["instruction"])
                if candidate_kind == "route":
                    route = next((item for item in latest.route_fragments if item.route_id == candidate_id), None)
                    candidate_instruction = route.instruction if route else candidate_instruction
                elif candidate_kind == "draft":
                    draft = next((item for item in latest.drafts if item.draft_id == candidate_id), None)
                    candidate_instruction = draft.instruction if draft else candidate_instruction
                item_case_id = self._full_agent_case_id(
                    request=request,
                    instruction=candidate_instruction,
                    suite_id=suite.suite_id,
                    item_id=candidate_id,
                )
                self._update_job(
                    job_id,
                    stage="full_agent",
                    progress=min(0.8, 0.32 + fallback_index / max(1, len(runnable_items)) * 0.4),
                    message=(
                        "Cumulative pipeline was bypassed after an internal stage failure; "
                        f"running item {fallback_index}/{len(runnable_items)} independently with Auto recovery."
                    ),
                    level="warning",
                    case_id=item_case_id,
                    suite_id=suite.suite_id,
                    artifact_refs={"execution_mode": "item_runner_fallback", "pipeline_fallback_reason": fallback_reason},
                )
                item = self._run_full_agent_item(
                    request=request,
                    job_id=job_id,
                    case_id=item_case_id,
                    instruction=candidate_instruction,
                    suite_id=suite.suite_id,
                    item_id=candidate_id,
                    item_kind=candidate_kind,
                    progress_base=0.32 + fallback_index / max(1, len(runnable_items)) * 0.4,
                )
                item["pipeline_fallback_reason"] = fallback_reason
                fallback_items.append(item)
                if request.stop_on_failure and not item.get("final_success"):
                    break
            successful = [item for item in fallback_items if item.get("final_success") is True]
            failed = next((item for item in fallback_items if item.get("final_success") is not True), None)
            failure_reason = str((failed or {}).get("failure_reason") or reason)
            return {
                "case_id": requested_case_id,
                "instruction": request.instruction,
                "suite_id": suite.suite_id,
                "success": bool(fallback_items) and not failed and len(successful) == len(runnable_items),
                "summary": (
                    f"Auto switched from cumulative pipeline to independent execution: "
                    f"{len(successful)}/{len(runnable_items)} item(s) passed."
                ),
                "failed_stage": "" if not failed else str(failed.get("failed_stage") or "Runner"),
                "failed_item_kind": "" if not failed else str(failed.get("kind") or ""),
                "failed_item_id": "" if not failed else str(failed.get("item_id") or ""),
                "failure_reason": "" if not failed else failure_reason,
                "architect_success": architect_success,
                "execution_mode": "item_runner_fallback",
                "pipeline_fallback_reason": fallback_reason,
                "pipeline_action_dsl": "",
                "pipeline_generated_code": "",
                "pipeline_runner_success": None,
                "pipeline_runner_summary": "Cumulative pipeline was not used; independent item Runner results are authoritative.",
                "pipeline_runner_report_path": "",
                "pipeline_failure_context": "" if not failed else failure_reason,
                "pipeline_triage": (failed or {}).get("triage") or {},
                "items": fallback_items,
            }

        self._update_job(
            job_id,
            stage="full_agent",
            progress=0.3,
            message=f"Architect 生成 {len(runnable_items)} 个可执行项；全自动将构建一条累计套件流水线，避免每个前缀重复执行。",
            suite_id=suite.suite_id,
            artifact_refs={"suite_id": suite.suite_id, "execution_mode": "suite_pipeline"},
        )

        items: list[dict[str, Any]] = []
        pipeline_action_dsl = ""
        pipeline_plan_parts: list[str] = []
        pipeline_segment_labels: list[str] = []
        pipeline_reexplored_item_ids: list[str] = []
        pipeline_contract_recovery_attempts: list[dict[str, Any]] = []
        disabled_route_asset_ids: set[str] = set()
        validated_route_asset_ids: set[str] = set()

        for index, candidate in enumerate(runnable_items, start=1):
            latest_suite = load_suite_by_id(suite.suite_id) or suite
            item_kind = str(candidate["kind"])
            item_id = str(candidate["item_id"])
            instruction = str(candidate["instruction"])
            route_asset_ids: list[str] = []
            provided_asset_target_text = ""
            if item_kind == "route":
                route = next((route for route in latest_suite.route_fragments if route.route_id == item_id), None)
                if route:
                    instruction = route.instruction
                    route_asset_ids = route_asset_ids_for_route(latest_suite, item_id)
                    provided_asset_target_text = _suite_route_reuse_target_text(latest_suite, item_id)
            elif item_kind == "draft":
                draft = next((draft for draft in latest_suite.drafts if draft.draft_id == item_id), None)
                if draft:
                    instruction = draft.instruction
                    route_asset_ids = route_asset_ids_for_draft(latest_suite, draft)
            auth_context = _suite_item_auth_context_text(
                latest_suite,
                item_kind=item_kind,
                item_id=item_id,
                fallback_instruction=instruction,
                global_instruction=request.instruction,
            )

            item_case_id = self._full_agent_case_id(
                request=request,
                instruction=instruction,
                suite_id=latest_suite.suite_id,
                item_id=item_id,
            )
            progress = 0.32 + (index - 1) / max(1, len(runnable_items)) * 0.45
            self._update_job(
                job_id,
                stage="full_agent",
                progress=progress,
                message=f"准备流水线项 {index}/{len(runnable_items)}：{item_kind} {item_id}。可复用前缀会作为产物加载，不再重新生成。",
                case_id=item_case_id,
                suite_id=latest_suite.suite_id,
            )

            flow = (
                None
                if request.platform_ephemeral
                else self._select_route_asset_flow(
                    instruction=instruction,
                    goal_instruction=request.instruction,
                    initial_url=request.initial_url,
                    auth_instruction=auth_context,
                    route_asset_ids=route_asset_ids or None,
                    match_limit=request.route_asset_match_limit,
                    direct_reuse_min_score=request.direct_reuse_min_score,
                    direct_for_provided_assets=item_kind in {"route", "direct_case"},
                    provided_asset_target_text=provided_asset_target_text,
                    excluded_asset_ids=disabled_route_asset_ids,
                )
            )
            if flow and self._route_asset_live_validation_enabled(request):
                expanded_ids_for_validation = set(str(asset_id) for asset_id in list(flow.get("expanded_asset_ids") or []))
                if expanded_ids_for_validation and not expanded_ids_for_validation <= validated_route_asset_ids:
                    validation = self._validate_route_asset_chain_live(
                        route_asset_ids=list(flow.get("asset_ids") or []),
                        initial_url=request.initial_url,
                        browser_headless=request.browser_headless,
                        job_id=job_id,
                    )
                    if validation.get("valid"):
                        validated_route_asset_ids.update(str(asset_id) for asset_id in list(validation.get("validated_asset_ids") or []))
                        self._update_job(
                            job_id,
                            stage="route_assets",
                            progress=min(0.78, progress + 0.02),
                            message=(
                                f"全局节点复用前校验通过：{', '.join(sorted(expanded_ids_for_validation))}。"
                            ),
                            case_id=item_case_id,
                            suite_id=latest_suite.suite_id,
                            artifact_refs={"route_asset_validation_passed_ids": sorted(expanded_ids_for_validation)},
                        )
                    else:
                        failed_asset_id = str(validation.get("failed_asset_id") or "")
                        if failed_asset_id:
                            disabled_route_asset_ids.add(failed_asset_id)
                        else:
                            disabled_route_asset_ids.update(expanded_ids_for_validation)
                        self._update_job(
                            job_id,
                            stage="route_assets",
                            progress=min(0.78, progress + 0.02),
                            message=(
                                "全局节点复用前校验失败，已本轮禁用相关节点并重新选择执行路径。"
                                f"失败节点：{failed_asset_id or 'unknown'}；原因：{validation.get('reason') or 'validation failed'}"
                            ),
                            level="warning",
                            case_id=item_case_id,
                            suite_id=latest_suite.suite_id,
                            artifact_refs={
                                "route_asset_validation_failed_asset_id": failed_asset_id,
                                "route_asset_validation_failure_reason": str(validation.get("reason") or ""),
                                "route_asset_validation_disabled_ids": sorted(disabled_route_asset_ids),
                            },
                        )
                        flow = self._select_route_asset_flow(
                            instruction=instruction,
                            goal_instruction=request.instruction,
                            initial_url=request.initial_url,
                            auth_instruction=auth_context,
                            route_asset_ids=route_asset_ids or None,
                            match_limit=request.route_asset_match_limit,
                            direct_reuse_min_score=request.direct_reuse_min_score,
                            direct_for_provided_assets=item_kind in {"route", "direct_case"},
                            provided_asset_target_text=provided_asset_target_text,
                            excluded_asset_ids=disabled_route_asset_ids,
                        )
            if flow:
                self._apply_route_asset_flow_to_case(
                    case_id=item_case_id,
                    instruction=instruction,
                    initial_url=request.initial_url,
                    request=request,
                    flow=flow,
                    suite_id=latest_suite.suite_id,
                    suite_item_id=item_id,
                )

            planner: PlannerRunResult | None = None
            generator: GeneratedTestResult | None = None
            segment_plan_markdown = ""
            segment_action_dsl = ""
            segment_source_dsls: list[tuple[str, str]] = []
            execution_path = "planner_generator_pipeline_segment"
            coverage_score = float(flow.get("coverage_score") or 0.0) if flow else 0.0
            flow_asset_ids = list(flow.get("asset_ids") or []) if flow else []
            expanded_flow_asset_ids = list(flow.get("expanded_asset_ids") or []) if flow else []
            nearest_parent_asset_id = expanded_flow_asset_ids[-1] if expanded_flow_asset_ids else ""
            prepared_prefix_labels = list(pipeline_segment_labels)
            setup_action_dsl = ""
            reuse_role = _reuse_role_for_flow(flow, has_pipeline_prefix=bool(pipeline_action_dsl))

            if flow and flow.get("can_run_direct"):
                execution_path = "route_asset_pipeline_segment"
                segment_plan_markdown = str(flow.get("plan_markdown") or "")
                segment_action_dsl = str(flow.get("setup_action_dsl") or "")
                setup_action_dsl = segment_action_dsl
                segment_source_dsls.append((f"{item_kind}:{item_id}:route_assets", segment_action_dsl))
                self._update_job(
                    job_id,
                    stage="route_assets",
                    progress=min(0.78, progress + 0.03),
                    message=f"全局节点已完整覆盖 {item_kind} {item_id}；本流水线片段跳过 Planner 和 Generator。",
                    case_id=item_case_id,
                    suite_id=latest_suite.suite_id,
                    artifact_refs={"route_asset_ids": flow_asset_ids},
                )
            else:
                context_parts: list[str] = []
                if pipeline_segment_labels:
                    _append_context_section(
                        context_parts,
                        "Already prepared pipeline prefix",
                        "\n".join(f"- {label}" for label in pipeline_segment_labels),
                    )
                if flow and flow.get("prepared_context"):
                    _append_context_section(
                        context_parts,
                        "Reusable global node artifacts",
                        str(flow.get("prepared_context") or ""),
                    )
                if pipeline_action_dsl:
                    _append_context_section(
                        context_parts,
                        "Pipeline instruction",
                        (
                            "The previous pipeline steps are already represented by verified Action DSL "
                            "and will run before this segment. Plan only the new tail behavior needed "
                            "for the current route or case."
                        ),
                    )
                setup_context = "\n\n".join(context_parts).strip()
                setup_action_dsl = _compose_action_dsl_sequence(
                    [
                        ("existing_pipeline", pipeline_action_dsl),
                        (f"{item_kind}:{item_id}:route_assets", str(flow.get("setup_action_dsl") or "") if flow else ""),
                    ],
                    divergent_prefix_policy="skip",
                )
                setup_action_dsl, setup_auth_filter_note = _filter_setup_action_dsl_for_auth_context(
                    setup_action_dsl,
                    auth_context,
                    instruction,
                )
                if setup_auth_filter_note:
                    setup_context = ""
                    pipeline_action_dsl = ""
                    pipeline_segment_labels = []
                    pipeline_plan_parts = []
                    self._update_job(
                        job_id,
                        stage="route_assets",
                        progress=min(0.78, progress + 0.03),
                        message=setup_auth_filter_note,
                        level="warning",
                        case_id=item_case_id,
                        suite_id=latest_suite.suite_id,
                    )
                setup_requires_login = _action_dsl_requires_login(setup_action_dsl)
                setup_reexplore_instruction = _setup_reexplore_instruction(
                    instruction=instruction,
                    auth_context=auth_context,
                    setup_action_dsl=setup_action_dsl,
                )
                planner = self.run_planner(
                    PlannerRequest(
                        instruction=instruction,
                        initial_url=request.initial_url,
                        llm_provider=request.llm_provider,
                        llm_model=request.llm_model,
                        case_id=item_case_id,
                        suite_id=latest_suite.suite_id,
                        suite_item_id=item_id,
                        platform_project_id=request.platform_project_id,
                        platform_suite_id=latest_suite.suite_id or request.platform_suite_id,
                        platform_case_id=item_id or request.platform_case_id,
                        browser_headless=request.browser_headless,
                        explorer_enabled=request.planner_explorer_enabled,
                        prepared_case_context=setup_context,
                        setup_action_dsl=setup_action_dsl,
                        setup_reexplore_instruction=setup_reexplore_instruction,
                        resolve_route_assets=False,
                        allow_recovery_without_assets=True,
                        allow_setup_failure_reexplore=(
                            setup_requires_login
                            or not _suite_item_requires_prior_business_state(
                                latest_suite,
                                item_kind=item_kind,
                                item_id=item_id,
                            )
                        ),
                        allow_planner_recovery_fallback=request.allow_planner_recovery_fallback,
                        max_permission_mode=request.max_permission_mode,
                        allow_security_challenges=request.allow_security_challenges,
                    ),
                    job_id=job_id,
                )
                if (
                    not planner.plan_markdown
                    and request.auto_heal
                    and request.allow_planner_recovery_fallback
                ):
                    return fallback_to_independent_items(
                        planner.error or f"Planner did not produce a plan for pipeline {item_kind} {item_id}."
                    )
                if not planner.plan_markdown:
                    reason = planner.error or f"Planner did not produce a plan for pipeline {item_kind} {item_id}."
                    self._update_job(
                        job_id,
                        stage="planner",
                        progress=min(0.8, progress + 0.04),
                        message=f"套件流水线在 {item_kind} {item_id} 的 Planner 阶段失败：{reason}",
                        level="error",
                        error=reason,
                        case_id=item_case_id,
                        suite_id=latest_suite.suite_id,
                        artifact_refs={
                            "failed_item_kind": item_kind,
                            "failed_item_id": item_id,
                            "failed_stage": "Planner",
                            "failure_reason": reason,
                        },
                    )
                    if item_kind == "route":
                        update_route_fragment(suite_id=latest_suite.suite_id, route_id=item_id, status="failed", last_error=reason)
                    elif item_kind == "draft":
                        update_draft_status(suite_id=latest_suite.suite_id, draft_id=item_id, status="failed", last_error=reason)
                    items.append(
                        _full_agent_stage_failure_item(
                            item_kind=item_kind,
                            item_id=item_id,
                            case_id=item_case_id,
                            instruction=instruction,
                            execution_path=execution_path,
                            reuse_role=reuse_role,
                            route_asset_ids=flow_asset_ids,
                            nearest_parent_asset_id=nearest_parent_asset_id,
                            coverage_score=coverage_score,
                            planner=planner,
                            failed_stage="Planner",
                            reason=reason,
                            action_dsl="",
                            setup_action_dsl=setup_action_dsl,
                            cumulative_action_dsl=setup_action_dsl or pipeline_action_dsl,
                            generated_code=_render_action_dsl_code(
                                action_dsl=setup_action_dsl or pipeline_action_dsl,
                                instruction=request.instruction,
                                initial_url=request.initial_url,
                            ),
                        )
                    )
                    return {
                        "case_id": requested_case_id,
                        "instruction": request.instruction,
                        "suite_id": latest_suite.suite_id,
                        "success": False,
                        "summary": f"套件流水线在 {item_kind} {item_id} 的 Planner 阶段失败，Runner 未启动。",
                        "failed_stage": "Planner",
                        "failed_item_kind": item_kind,
                        "failed_item_id": item_id,
                        "failure_reason": reason,
                        "architect_success": architect_success,
                        "execution_mode": "suite_pipeline",
                        "pipeline_action_dsl": pipeline_action_dsl,
                        "pipeline_generated_code": _render_action_dsl_code(
                            action_dsl=pipeline_action_dsl,
                            instruction=request.instruction,
                            initial_url=request.initial_url,
                        ),
                        "pipeline_runner_success": None,
                        "pipeline_runner_summary": "Runner 未启动。",
                        "pipeline_runner_report_path": "",
                        "pipeline_failure_context": reason,
                        "pipeline_triage": {},
                        "items": items,
                    }
                generator_setup_action_dsl = "" if planner.setup_reexplore_used else setup_action_dsl
                generator_setup_context = "" if planner.setup_reexplore_used else setup_context
                generator_instruction = (
                    setup_reexplore_instruction
                    if planner.setup_reexplore_used and setup_reexplore_instruction
                    else instruction
                )
                verified_login_path = bool(
                    _action_dsl_requires_login(generator_setup_action_dsl)
                    and planner.planner_live_observed
                    and not planner.planner_recovery_used
                )
                generator_verify_with_runner = False
                generator = self.run_generator(
                    GeneratorRequest(
                        instruction=generator_instruction,
                        initial_url=request.initial_url,
                        llm_provider=request.llm_provider,
                        llm_model=request.llm_model,
                        case_id=item_case_id,
                        suite_id=latest_suite.suite_id,
                        suite_item_id=item_id,
                        platform_project_id=request.platform_project_id,
                        platform_suite_id=latest_suite.suite_id or request.platform_suite_id,
                        platform_case_id=item_id or request.platform_case_id,
                        platform_scenario_id=request.platform_scenario_id,
                        platform_writeback_case_id=request.platform_writeback_case_id,
                        platform_writeback_enabled=request.platform_writeback_enabled,
                        approved_plan=planner.plan_markdown,
                        verify_with_runner=generator_verify_with_runner,
                        browser_headless=request.browser_headless,
                        setup_action_dsl=generator_setup_action_dsl,
                        setup_context=generator_setup_context,
                        resolve_route_assets=False,
                    ),
                    job_id=job_id,
                )
                if not generator.action_dsl.strip() and request.auto_heal and request.allow_planner_recovery_fallback:
                    return fallback_to_independent_items(
                        generator.error or f"Generator did not produce Action DSL for pipeline {item_kind} {item_id}."
                    )
                if not generator.action_dsl.strip():
                    reason = generator.error or f"Generator did not produce Action DSL for pipeline {item_kind} {item_id}."
                    self._update_job(
                        job_id,
                        stage="generator",
                        progress=min(0.8, progress + 0.06),
                        message=f"套件流水线在 {item_kind} {item_id} 的 Generator 阶段失败：{reason}",
                        level="error",
                        error=reason,
                        case_id=item_case_id,
                        suite_id=latest_suite.suite_id,
                        artifact_refs={
                            "failed_item_kind": item_kind,
                            "failed_item_id": item_id,
                            "failed_stage": "Generator",
                            "failure_reason": reason,
                        },
                    )
                    if item_kind == "route":
                        update_route_fragment(
                            suite_id=latest_suite.suite_id,
                            route_id=item_id,
                            status="failed",
                            plan_markdown=planner.plan_markdown,
                            action_dsl=generator.action_dsl,
                            generated_code=generator.code,
                            generated_code_origin="generator",
                            last_error=reason,
                        )
                    elif item_kind == "draft":
                        update_draft_status(
                            suite_id=latest_suite.suite_id,
                            draft_id=item_id,
                            status="failed",
                            plan_markdown=planner.plan_markdown,
                            action_dsl=generator.action_dsl,
                            generated_code=generator.code,
                            generated_code_origin="generator",
                            last_error=reason,
                        )
                    items.append(
                        _full_agent_stage_failure_item(
                            item_kind=item_kind,
                            item_id=item_id,
                            case_id=item_case_id,
                            instruction=instruction,
                            execution_path=execution_path,
                            reuse_role=reuse_role,
                            route_asset_ids=flow_asset_ids,
                            nearest_parent_asset_id=nearest_parent_asset_id,
                            coverage_score=coverage_score,
                            planner=planner,
                            generator=generator,
                            failed_stage="Generator",
                            reason=reason,
                            plan_markdown=planner.plan_markdown,
                            action_dsl=generator.action_dsl,
                            setup_action_dsl=setup_action_dsl,
                            cumulative_action_dsl=setup_action_dsl,
                            generated_code=generator.code,
                        )
                    )
                    return {
                        "case_id": requested_case_id,
                        "instruction": request.instruction,
                        "suite_id": latest_suite.suite_id,
                        "success": False,
                        "summary": f"套件流水线在 {item_kind} {item_id} 的 Generator 阶段失败，Runner 未启动。",
                        "failed_stage": "Generator",
                        "failed_item_kind": item_kind,
                        "failed_item_id": item_id,
                        "failure_reason": reason,
                        "architect_success": architect_success,
                        "execution_mode": "suite_pipeline",
                        "pipeline_action_dsl": pipeline_action_dsl,
                        "pipeline_generated_code": _render_action_dsl_code(
                            action_dsl=pipeline_action_dsl,
                            instruction=request.instruction,
                            initial_url=request.initial_url,
                        ),
                        "pipeline_runner_success": None,
                        "pipeline_runner_summary": "Runner 未启动。",
                        "pipeline_runner_report_path": "",
                        "pipeline_failure_context": reason,
                        "pipeline_triage": {},
                        "items": items,
                    }
                segment_plan_markdown = planner.plan_markdown
                if planner.setup_reexplore_used:
                    pipeline_reexplored_item_ids.append(item_id)
                    pipeline_action_dsl = ""
                    pipeline_segment_labels = []
                    pipeline_plan_parts = []
                    prepared_prefix_labels = []
                    segment_action_dsl = generator.action_dsl
                    segment_source_dsls = [(f"{item_kind}:{item_id}:reexplored_full_route", segment_action_dsl)]
                else:
                    segment_action_dsl = _strip_action_dsl_prefix(generator.action_dsl, generator_setup_action_dsl)
                    segment_source_dsls.append((f"{item_kind}:{item_id}:tail", segment_action_dsl))

            pipeline_merge_policy = (
                "skip"
                if segment_source_dsls and all(label.endswith(":route_assets") for label, _raw_dsl in segment_source_dsls)
                else "append_tail"
            )
            new_pipeline_action_dsl = _compose_action_dsl_sequence(
                [("existing_pipeline", pipeline_action_dsl), *segment_source_dsls],
                divergent_prefix_policy=pipeline_merge_policy,
            )
            if not new_pipeline_action_dsl.strip():
                raise ValueError(f"Pipeline item {item_kind} {item_id} has no runnable Action DSL.")
            pipeline_action_dsl = new_pipeline_action_dsl
            label = f"{item_kind} {item_id}"
            pipeline_segment_labels.append(label)
            if segment_plan_markdown.strip():
                pipeline_plan_parts.append(f"## {label}\n\n{segment_plan_markdown.strip()}")
            cumulative_plan_markdown = "\n\n".join(pipeline_plan_parts).strip()
            cumulative_generated_code = _render_action_dsl_code(
                action_dsl=pipeline_action_dsl,
                instruction=instruction,
                initial_url=request.initial_url,
            )

            item_state = self._ensure_case_state(
                case_id=item_case_id,
                instruction=instruction,
                initial_url=request.initial_url,
                llm_provider=request.llm_provider,
                llm_model=request.llm_model,
                platform_project_id=request.platform_project_id,
                platform_suite_id=latest_suite.suite_id or request.platform_suite_id,
                platform_case_id=item_id or request.platform_case_id,
            )
            self._update_case(
                item_state,
                stage="pipeline_segment_ready",
                message="Pipeline segment artifacts prepared.",
                route_asset_ids=flow_asset_ids,
                plan_markdown=segment_plan_markdown or cumulative_plan_markdown,
                action_dsl=pipeline_action_dsl,
                generated_code=cumulative_generated_code,
                **self._suite_item_state_updates(suite_id=latest_suite.suite_id, item_id=item_id),
            )
            if item_kind == "route":
                route_segment_code = _render_action_dsl_code(
                    action_dsl=_compose_action_dsl_sequence(segment_source_dsls),
                    instruction=instruction,
                    initial_url=request.initial_url,
                )
                update_route_fragment(
                    suite_id=latest_suite.suite_id,
                    route_id=item_id,
                    status="generated",
                    plan_markdown=segment_plan_markdown,
                    action_dsl=_compose_action_dsl_sequence(segment_source_dsls),
                    generated_code=route_segment_code,
                    generated_code_origin="action_dsl",
                )
            elif item_kind == "draft":
                update_draft_status(
                    suite_id=latest_suite.suite_id,
                    draft_id=item_id,
                    status="generated",
                    plan_markdown=segment_plan_markdown or cumulative_plan_markdown,
                    action_dsl=pipeline_action_dsl,
                    generated_code=cumulative_generated_code,
                    generated_code_origin="action_dsl",
                )

            items.append(
                {
                    "kind": item_kind,
                    "item_id": item_id,
                    "case_id": item_case_id,
                    "instruction": instruction,
                    "execution_path": execution_path,
                    "reuse_role": reuse_role,
                    "route_asset_ids": flow_asset_ids,
                    "nearest_parent_asset_id": nearest_parent_asset_id,
                    "prepared_prefix_labels": prepared_prefix_labels,
                    "coverage_score": coverage_score,
                    "planner_success": planner.success if planner else None,
                    "planner_recovery_used": _planner_recovery_used(planner),
                    "generator_success": generator.success if generator else None,
                    "generator_summary": generator.summary if generator else "",
                    "generator_error": generator.error if generator else "",
                    "runner_success": None,
                    "healer_success": None,
                    "healer_attempted": False,
                    "healer_skip_reason": "",
                    "triage": {},
                    "rerun_success": None,
                    "final_success": None,
                    "blocked_by_pipeline_failure": False,
                    "blocked_reason": "",
                    "report_path": "",
                    "runner_summary": "",
                    "promoted_asset_id": "",
                    "plan_markdown": segment_plan_markdown,
                    "pipeline_segment_label": label,
                    "pipeline_segment_action_dsl": _compose_action_dsl_sequence(segment_source_dsls),
                    "cumulative_action_dsl": pipeline_action_dsl,
                    "generated_code": cumulative_generated_code,
                    "final_code_origin": "action_dsl",
                    "final_code_verified": False,
                    "setup_action_dsl_step_count": _action_dsl_step_count(setup_action_dsl),
                    "pipeline_segment_action_dsl_step_count": _action_dsl_step_count(_compose_action_dsl_sequence(segment_source_dsls)),
                    "cumulative_action_dsl_step_count": _action_dsl_step_count(pipeline_action_dsl),
                }
            )

        pipeline_action_dsl, final_pipeline_auth_filter_note = _filter_setup_action_dsl_for_auth_context(
            pipeline_action_dsl,
            request.instruction,
        )
        if final_pipeline_auth_filter_note:
            self._update_job(
                job_id,
                stage="runner",
                progress=0.8,
                message=final_pipeline_auth_filter_note,
                level="error",
                case_id=requested_case_id,
                suite_id=suite.suite_id,
            )
            return {
                "case_id": requested_case_id,
                "instruction": request.instruction,
                "suite_id": suite.suite_id,
                "success": False,
                "summary": "Suite pipeline auth strategy conflict; Runner was not started.",
                "failed_stage": "Runner",
                "failure_reason": final_pipeline_auth_filter_note,
                "architect_success": architect_success,
                "execution_mode": "suite_pipeline",
                "pipeline_action_dsl": "",
                "pipeline_generated_code": "",
                "pipeline_runner_success": None,
                "pipeline_runner_summary": "Runner not started because the pipeline auth strategy conflicts with the current goal.",
                "pipeline_runner_report_path": "",
                "pipeline_failure_context": final_pipeline_auth_filter_note,
                "pipeline_triage": {},
                "items": items,
            }

        if not pipeline_action_dsl.strip():
            raise ValueError("The suite pipeline did not produce runnable Action DSL.")

        latest_suite = load_suite_by_id(suite.suite_id) or suite
        pipeline_contract_gaps = _suite_pipeline_contract_gaps(
            latest_suite,
            runnable_items,
            pipeline_action_dsl,
        )
        if pipeline_contract_gaps and request.auto_heal:
            recovery_instruction = _suite_pipeline_recovery_instruction(
                request_instruction=request.instruction,
                suite=latest_suite,
                runnable_items=runnable_items,
                gaps=pipeline_contract_gaps,
            )
            recovery_case_id = self._full_agent_case_id(
                request=request,
                instruction=recovery_instruction,
                suite_id=latest_suite.suite_id,
                item_id="suite_contract_recovery",
            )
            for cycle in range(1, _auto_recovery_cycle_limit(request) + 1):
                self._update_job(
                    job_id,
                    stage="planner",
                    progress=min(0.81, 0.76 + cycle * 0.01),
                    message=(
                        f"Suite coverage recovery {cycle}: Planner is rebuilding the complete route because "
                        f"{len(pipeline_contract_gaps)} item(s) were missing from the cumulative Action DSL."
                    ),
                    level="warning",
                    case_id=recovery_case_id,
                    suite_id=latest_suite.suite_id,
                    artifact_refs={"pipeline_contract_gaps": pipeline_contract_gaps},
                )
                recovery_planner = self.run_planner(
                    PlannerRequest(
                        instruction=recovery_instruction,
                        initial_url=request.initial_url or latest_suite.initial_url,
                        llm_provider=request.llm_provider,
                        llm_model=request.llm_model,
                        case_id=recovery_case_id,
                        suite_id=latest_suite.suite_id,
                        suite_item_id="suite_contract_recovery",
                        platform_project_id=request.platform_project_id,
                        platform_suite_id=latest_suite.suite_id or request.platform_suite_id,
                        platform_case_id="suite_contract_recovery",
                        browser_headless=request.browser_headless,
                        explorer_enabled=request.planner_explorer_enabled,
                        resolve_route_assets=False,
                        allow_recovery_without_assets=True,
                        allow_setup_failure_reexplore=False,
                        allow_planner_recovery_fallback=request.allow_planner_recovery_fallback,
                        max_permission_mode=request.max_permission_mode,
                        allow_security_challenges=request.allow_security_challenges,
                    ),
                    job_id=job_id,
                )
                attempt: dict[str, Any] = {
                    "cycle": cycle,
                    "planner_success": bool(recovery_planner.plan_markdown.strip()),
                    "generator_success": False,
                    "missing_item_count_before": len(pipeline_contract_gaps),
                    "missing_item_count_after": len(pipeline_contract_gaps),
                }
                if not recovery_planner.plan_markdown.strip():
                    attempt["error"] = recovery_planner.error or "Planner returned no cumulative recovery plan."
                    pipeline_contract_recovery_attempts.append(attempt)
                    continue
                self._update_job(
                    job_id,
                    stage="generator",
                    progress=min(0.815, 0.775 + cycle * 0.01),
                    message=f"Suite coverage recovery {cycle}: Generator is rebuilding complete Action DSL.",
                    case_id=recovery_case_id,
                    suite_id=latest_suite.suite_id,
                )
                recovery_generator = self.run_generator(
                    GeneratorRequest(
                        instruction=recovery_instruction,
                        initial_url=request.initial_url or latest_suite.initial_url,
                        llm_provider=request.llm_provider,
                        llm_model=request.llm_model,
                        case_id=recovery_case_id,
                        suite_id=latest_suite.suite_id,
                        suite_item_id="suite_contract_recovery",
                        platform_project_id=request.platform_project_id,
                        platform_suite_id=latest_suite.suite_id or request.platform_suite_id,
                        platform_case_id="suite_contract_recovery",
                        platform_scenario_id=request.platform_scenario_id,
                        platform_writeback_case_id=request.platform_writeback_case_id,
                        platform_writeback_enabled=request.platform_writeback_enabled,
                        approved_plan=recovery_planner.plan_markdown,
                        verify_with_runner=False,
                        browser_headless=request.browser_headless,
                        resolve_route_assets=False,
                    ),
                    job_id=job_id,
                )
                attempt["generator_success"] = bool(recovery_generator.action_dsl.strip())
                if not recovery_generator.action_dsl.strip():
                    attempt["error"] = recovery_generator.error or "Generator returned no cumulative recovery Action DSL."
                    pipeline_contract_recovery_attempts.append(attempt)
                    continue
                candidate_gaps = _suite_pipeline_contract_gaps(
                    latest_suite,
                    runnable_items,
                    recovery_generator.action_dsl,
                )
                attempt["missing_item_count_after"] = len(candidate_gaps)
                attempt["remaining_gaps"] = candidate_gaps
                pipeline_contract_recovery_attempts.append(attempt)
                if candidate_gaps:
                    pipeline_contract_gaps = candidate_gaps
                    recovery_instruction = _suite_pipeline_recovery_instruction(
                        request_instruction=request.instruction,
                        suite=latest_suite,
                        runnable_items=runnable_items,
                        gaps=pipeline_contract_gaps,
                    )
                    continue
                pipeline_action_dsl = recovery_generator.action_dsl
                pipeline_plan_parts = [
                    "## Suite semantic coverage recovery\n\n" + recovery_planner.plan_markdown.strip()
                ]
                pipeline_contract_gaps = []
                break

        if pipeline_contract_gaps:
            failure_reason = (
                "Suite semantic coverage gate rejected the cumulative Action DSL because required business stages "
                f"are still missing after automatic recovery: {json.dumps(pipeline_contract_gaps, ensure_ascii=False)}"
            )
            self._update_job(
                job_id,
                stage="generator",
                progress=0.82,
                message="Suite semantic coverage remains incomplete; Runner was not started to prevent a false PASS.",
                level="error",
                error=failure_reason,
                case_id=requested_case_id,
                suite_id=latest_suite.suite_id,
                artifact_refs={
                    "pipeline_contract_gaps": pipeline_contract_gaps,
                    "pipeline_contract_recovery_attempts": pipeline_contract_recovery_attempts,
                },
            )
            return {
                "case_id": requested_case_id,
                "instruction": request.instruction,
                "suite_id": latest_suite.suite_id,
                "success": False,
                "summary": "Suite semantic coverage is incomplete; Runner was intentionally not started.",
                "failed_stage": "Generator",
                "failed_item_kind": "suite_pipeline",
                "failed_item_id": latest_suite.suite_id,
                "failure_reason": failure_reason,
                "architect_success": architect_success,
                "execution_mode": "suite_pipeline",
                "pipeline_action_dsl": pipeline_action_dsl,
                "pipeline_generated_code": _render_action_dsl_code(
                    action_dsl=pipeline_action_dsl,
                    instruction=request.instruction,
                    initial_url=request.initial_url or latest_suite.initial_url,
                ),
                "pipeline_runner_success": None,
                "pipeline_runner_summary": "Runner not started because semantic coverage was incomplete.",
                "pipeline_runner_report_path": "",
                "pipeline_failure_context": failure_reason,
                "pipeline_triage": {},
                "pipeline_contract_gaps": pipeline_contract_gaps,
                "pipeline_contract_recovery_attempts": pipeline_contract_recovery_attempts,
                "pipeline_reexplored_item_ids": pipeline_reexplored_item_ids,
                "items": items,
            }

        pipeline_plan_markdown = "\n\n".join(pipeline_plan_parts).strip()
        pipeline_generated_code = _render_action_dsl_code(
            action_dsl=pipeline_action_dsl,
            instruction=request.instruction,
            initial_url=request.initial_url,
        )
        self._update_job(
            job_id,
            stage="runner",
            progress=0.82,
            message="所有流水线片段已准备完成。Runner 将从头到最终目标执行一次累计 Playwright 流程。",
            case_id=requested_case_id,
            suite_id=suite.suite_id,
            artifact_refs={"pipeline_item_count": len(items)},
        )
        run_bundle = self._run_full_agent_runner_with_heal(
            request=request,
            job_id=job_id,
            case_id=requested_case_id,
            instruction=request.instruction,
            generated_code=pipeline_generated_code,
            plan_markdown=pipeline_plan_markdown,
            action_dsl=pipeline_action_dsl,
            suite_id=suite.suite_id,
        )
        final_runner: RunnerResult = run_bundle["final_runner"]
        pipeline_plan_markdown = str(run_bundle.get("final_plan_markdown") or pipeline_plan_markdown)
        pipeline_action_dsl = str(run_bundle.get("final_action_dsl") or pipeline_action_dsl)
        pipeline_generated_code = str(run_bundle.get("final_generated_code") or pipeline_generated_code)
        pipeline_code_origin = str(run_bundle.get("final_code_origin") or "")
        run_dir = str(Path(final_runner.report_path).parent) if final_runner.report_path else ""
        latest_suite = load_suite_by_id(suite.suite_id) or suite
        post_runner_contract_gaps = _suite_pipeline_contract_gaps(
            latest_suite,
            runnable_items,
            pipeline_action_dsl,
        )
        semantic_post_failure = bool(final_runner.success and post_runner_contract_gaps)
        if semantic_post_failure:
            pipeline_contract_gaps = post_runner_contract_gaps
            blocked_reason = (
                "Runner passed, but the final recovery Action DSL failed the suite semantic coverage gate: "
                f"{json.dumps(post_runner_contract_gaps, ensure_ascii=False)}"
            )
            self._update_job(
                job_id,
                stage="generator",
                progress=0.94,
                message="Runner candidate passed but omitted required suite stages; the result was rejected as a false PASS.",
                level="error",
                error=blocked_reason,
                case_id=requested_case_id,
                suite_id=latest_suite.suite_id,
                artifact_refs={"pipeline_contract_gaps": post_runner_contract_gaps},
            )
        else:
            blocked_reason = "" if final_runner.success else _suite_pipeline_failure_block_reason(final_runner)
        final_success = bool(final_runner.success and not semantic_post_failure)
        for item in items:
            promoted_asset_id = ""
            if item["kind"] == "route":
                updated_suite = None
                if final_success:
                    segment_action_dsl_for_asset = str(item.get("pipeline_segment_action_dsl") or "")
                    segment_generated_code_for_asset = _render_action_dsl_code(
                        action_dsl=segment_action_dsl_for_asset,
                        instruction=str(item.get("instruction") or request.instruction),
                        initial_url=request.initial_url,
                    )
                    updated_suite = update_route_fragment(
                        suite_id=suite.suite_id,
                        route_id=str(item["item_id"]),
                        status="runner_passed",
                        plan_markdown=str(item.get("plan_markdown") or ""),
                        action_dsl=segment_action_dsl_for_asset,
                        generated_code=segment_generated_code_for_asset,
                        generated_code_origin=pipeline_code_origin,
                        runner_run_dir=run_dir,
                        last_error="",
                    )
                if (
                    updated_suite
                    and not request.platform_ephemeral
                    and item.get("execution_path") != "route_asset_pipeline_segment"
                ):
                    route = next((candidate for candidate in updated_suite.route_fragments if candidate.route_id == item["item_id"]), None)
                    if route:
                        promoted = promote_route_fragment_to_asset(updated_suite, route, initial_url=request.initial_url)
                        if promoted:
                            promoted_asset_id = promoted.asset_id
            elif item["kind"] == "draft":
                if final_success:
                    update_draft_status(
                        suite_id=suite.suite_id,
                        draft_id=str(item["item_id"]),
                        status="runner_passed",
                        verified_case_id=str(item["case_id"]),
                        runner_run_dir=run_dir,
                        last_error="",
                        generated_code_origin=pipeline_code_origin,
                    )
            try:
                item_state = self.get_case_state(str(item["case_id"]))
                self._update_case(
                    item_state,
                    stage="runner_passed" if final_success else "pipeline_runner_failed",
                    message=final_runner.summary or final_runner.error or blocked_reason or "Pipeline Runner finished.",
                    runner_result=final_runner.model_dump() if final_success else {},
                    failure_context="" if final_success else blocked_reason,
                    report_path=final_runner.report_path,
                    screenshots=final_runner.screenshots if final_success else [],
                    trace_paths=final_runner.trace_paths if final_success else [],
                    videos=final_runner.videos if final_success else [],
                    plan_markdown=pipeline_plan_markdown,
                    action_dsl=pipeline_action_dsl,
                    generated_code=pipeline_generated_code,
                    generated_code_origin=pipeline_code_origin,
                )
            except Exception:
                pass
            item.update(
                {
                    "runner_success": run_bundle["runner"].success if final_success else None,
                    "planner_retry_attempted": bool(run_bundle.get("planner_retry_attempted")),
                    "planner_retry_success": run_bundle.get("planner_retry_success"),
                    "planner_retry_summary": str(run_bundle.get("planner_retry_summary") or ""),
                    "planner_retry_error": str(run_bundle.get("planner_retry_error") or ""),
                    "generator_retry_attempted": bool(run_bundle.get("generator_retry_attempted")),
                    "generator_retry_success": run_bundle.get("generator_retry_success"),
                    "generator_retry_summary": str(run_bundle.get("generator_retry_summary") or ""),
                    "generator_retry_error": str(run_bundle.get("generator_retry_error") or ""),
                    "auto_recovery_attempts": list(run_bundle.get("auto_recovery_attempts") or []),
                    "auto_recovery_stop_reason": str(run_bundle.get("auto_recovery_stop_reason") or ""),
                    "repair_history": list(run_bundle.get("repair_history") or []),
                    "healing_input": dict(run_bundle.get("healing_input") or {}),
                    "healing_started": bool(run_bundle.get("healing_started")),
                    "healing_outcome": dict(run_bundle.get("healing_outcome") or {}),
                    "terminal_status": str(run_bundle.get("terminal_status") or ""),
                    "healer_success": run_bundle["healer"].success if run_bundle["healer"] else None,
                    "healer_attempted": bool(run_bundle.get("healer_attempted")),
                    "healer_skip_reason": str(run_bundle.get("healer_skip_reason") or "") or ("" if final_success else blocked_reason),
                    # The cumulative suite Runner is the only execution that failed.
                    # Individual items were not run independently, so attaching the
                    # pipeline triage to every item would falsely claim item-level
                    # failure evidence. Keep that diagnosis at pipeline_triage only.
                    "triage": {},
                    "rerun_success": run_bundle["rerun"].success if run_bundle["rerun"] else None,
                    "final_success": True if final_success else None,
                    "blocked_by_pipeline_failure": not final_success,
                    "blocked_reason": blocked_reason,
                    "report_path": final_runner.report_path,
                    "runner_summary": final_runner.summary if final_success else "",
                    "promoted_asset_id": promoted_asset_id,
                    "final_code_origin": pipeline_code_origin,
                    "final_code_verified": bool(final_success and run_bundle.get("final_code_verified")),
                }
            )

        success_count = sum(1 for item in items if item.get("final_success") is True)
        blocked_count = sum(1 for item in items if item.get("blocked_by_pipeline_failure"))
        summary = (
            f"套件流水线 Runner 通过，已证明 {success_count}/{len(items)} 个执行项通过。"
            if final_success
            else f"套件流水线 Runner 未通过，0/{len(items)} 个执行项被证明通过，{blocked_count} 个执行项未单独执行/未能证明。"
        )
        pipeline_failure_context = (
            ""
            if final_success
            else blocked_reason if semantic_post_failure else _failure_context_from_runner(final_runner, run_dir=run_dir)
        )
        if pipeline_failure_context:
            self._update_job(
                job_id,
                stage="runner",
                progress=0.94,
                message=f"套件流水线 Runner 阶段失败：{pipeline_failure_context}",
                level="error",
                error=pipeline_failure_context,
                case_id=requested_case_id,
                suite_id=latest_suite.suite_id,
                artifact_refs={
                    "failed_item_kind": "suite_pipeline",
                    "failed_item_id": latest_suite.suite_id,
                    "failed_stage": "Runner",
                    "failure_reason": pipeline_failure_context,
                },
            )
        return {
            "case_id": requested_case_id,
            "instruction": request.instruction,
            "suite_id": latest_suite.suite_id,
            "success": final_success,
            "summary": summary,
            "failed_stage": "" if final_success else "Generator" if semantic_post_failure else "Runner",
            "failed_item_kind": "" if final_success else "suite_pipeline",
            "failed_item_id": "" if final_success else latest_suite.suite_id,
            "failure_reason": pipeline_failure_context,
            "architect_success": architect_success,
            "execution_mode": "suite_pipeline",
            "pipeline_action_dsl": pipeline_action_dsl,
            "pipeline_generated_code": pipeline_generated_code,
            "pipeline_generated_code_origin": pipeline_code_origin,
            "pipeline_code_verified": bool(final_success and run_bundle.get("final_code_verified")),
            "pipeline_contract_gaps": pipeline_contract_gaps,
            "pipeline_contract_recovery_attempts": pipeline_contract_recovery_attempts,
            "pipeline_reexplored_item_ids": pipeline_reexplored_item_ids,
            "pipeline_runner_success": final_success,
            "pipeline_runner_summary": final_runner.summary,
            "pipeline_runner_report_path": final_runner.report_path,
            "pipeline_failure_context": pipeline_failure_context,
            "pipeline_triage": run_bundle["triage"].model_dump() if not final_success and run_bundle.get("triage") else {},
            "repair_history": list(run_bundle.get("repair_history") or []),
            "healing_input": dict(run_bundle.get("healing_input") or {}),
            "healing_started": bool(run_bundle.get("healing_started")),
            "healing_outcome": dict(run_bundle.get("healing_outcome") or {}),
            "terminal_status": str(run_bundle.get("terminal_status") or ""),
            "verified_version": dict(run_bundle.get("verified_version") or {}),
            "items": items,
        }

    def _write_full_agent_chain_artifacts(
        self,
        *,
        job_id: str,
        result: dict[str, Any],
        run_dir: Path,
        include_route_assets: bool = True,
    ) -> dict[str, Any]:
        job_state = load_job_state(job_id)
        result["harness_timeline"] = _merge_harness_timeline(
            result.get("harness_timeline") or [],
            job_state.harness_timeline if job_state else [],
        )

        # Route asset libraries are Agent-owned persistence and are removed.
        # Keep the chain artifact for execution diagnostics, but never create
        # or advertise an asset-library file.
        asset_library_path = None
        asset_library: dict[str, Any] = {}
        promoted_refs = _promoted_route_asset_refs_from_items(
            [item for item in list(result.get("items") or []) if isinstance(item, dict)]
        )
        result.update(promoted_refs)
        pipeline_chain = _build_full_agent_pipeline_chain(
            job_id=job_id,
            result=result,
            asset_library_path=str(asset_library_path or ""),
            asset_library_snapshot=asset_library,
        )
        pipeline_chain_path = run_dir / "pipeline_chain.json"
        pipeline_chain_path.write_text(
            json.dumps(pipeline_chain, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        result["pipeline_chain_path"] = str(pipeline_chain_path)
        refs: dict[str, Any] = {"pipeline_chain_path": str(pipeline_chain_path)}
        if asset_library_path is not None:
            result["asset_library_path"] = str(asset_library_path)
            refs["asset_library_path"] = str(asset_library_path)
        refs.update(promoted_refs)
        large_artifacts = (
            ("pipeline_action_dsl", "pipeline_action_dsl.json"),
            ("pipeline_generated_code", "pipeline_generated_code.spec.ts"),
            ("pipeline_failure_context", "pipeline_failure_context.md"),
        )
        for field, filename in large_artifacts:
            text = str(result.get(field) or "")
            if not text.strip():
                continue
            path = run_dir / filename
            path.write_text(text, encoding="utf-8")
            path_key = f"{field}_path"
            result[path_key] = str(path)
            refs[path_key] = str(path)

        healing_dir = run_dir / "healing"
        healing_input_paths: list[str] = []
        repair_history_paths: list[str] = []
        healing_outcome_paths: list[str] = []
        repair_episode_paths: list[str] = []
        harness_timeline_paths: list[str] = []

        def write_healing_json(value: Any, filename: str, paths: list[str]) -> str:
            if value in (None, "", [], {}):
                return ""
            healing_dir.mkdir(parents=True, exist_ok=True)
            path = healing_dir / filename
            path.write_text(
                json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
                encoding="utf-8",
            )
            paths.append(str(path))
            return str(path)

        top_healing_input_path = write_healing_json(
            result.get("healing_input"),
            "pipeline-healing-input.json",
            healing_input_paths,
        )
        top_repair_history_path = write_healing_json(
            result.get("repair_history"),
            "pipeline-repair-history.json",
            repair_history_paths,
        )
        top_healing_outcome_path = write_healing_json(
            result.get("healing_outcome"),
            "pipeline-healing-outcome.json",
            healing_outcome_paths,
        )
        top_repair_episode_path = write_healing_json(
            result.get("repair_episode"),
            "pipeline-repair-episode.json",
            repair_episode_paths,
        )
        top_harness_timeline_path = write_healing_json(
            result.get("harness_timeline"),
            "pipeline-harness-timeline.json",
            harness_timeline_paths,
        )
        if top_healing_input_path:
            result["healing_input_path"] = top_healing_input_path
        if top_repair_history_path:
            result["repair_history_path"] = top_repair_history_path
        if top_healing_outcome_path:
            result["healing_outcome_path"] = top_healing_outcome_path
        if top_repair_episode_path:
            result["repair_episode_path"] = top_repair_episode_path
        if top_harness_timeline_path:
            result["harness_timeline_path"] = top_harness_timeline_path
        for index, item in enumerate(list(result.get("items") or []), start=1):
            if not isinstance(item, dict):
                continue
            input_path = write_healing_json(
                item.get("healing_input"),
                f"item_{index:03d}_healing-input.json",
                healing_input_paths,
            )
            history_path = write_healing_json(
                item.get("repair_history"),
                f"item_{index:03d}_repair-history.json",
                repair_history_paths,
            )
            outcome_path = write_healing_json(
                item.get("healing_outcome"),
                f"item_{index:03d}_healing-outcome.json",
                healing_outcome_paths,
            )
            episode_path = write_healing_json(
                item.get("repair_episode"),
                f"item_{index:03d}_repair-episode.json",
                repair_episode_paths,
            )
            timeline_path = write_healing_json(
                item.get("harness_timeline"),
                f"item_{index:03d}_harness-timeline.json",
                harness_timeline_paths,
            )
            if input_path:
                item["healing_input_path"] = input_path
            if history_path:
                item["repair_history_path"] = history_path
            if outcome_path:
                item["healing_outcome_path"] = outcome_path
            if episode_path:
                item["repair_episode_path"] = episode_path
            if timeline_path:
                item["harness_timeline_path"] = timeline_path

        latest_code_paths: list[str] = []
        verified_code_paths: list[str] = []
        latest_action_dsl_paths: list[str] = []
        verified_action_dsl_paths: list[str] = []
        execution_mode = str(result.get("execution_mode") or "item_runner")
        pipeline_code_path = str(result.get("pipeline_generated_code_path") or "")
        if execution_mode == "suite_pipeline" and pipeline_code_path:
            latest_code_paths.append(pipeline_code_path)
            pipeline_action_dsl_path = str(result.get("pipeline_action_dsl_path") or "")
            if pipeline_action_dsl_path:
                latest_action_dsl_paths.append(pipeline_action_dsl_path)
            result["final_generated_code_path"] = pipeline_code_path
            refs["final_generated_code_path"] = pipeline_code_path
            if bool(result.get("success")) and bool(result.get("pipeline_code_verified")):
                verified_code_paths.append(pipeline_code_path)
                if pipeline_action_dsl_path:
                    verified_action_dsl_paths.append(pipeline_action_dsl_path)
        else:
            code_dir = run_dir / "playwright"
            for index, item in enumerate(list(result.get("items") or []), start=1):
                if not isinstance(item, dict):
                    continue
                code = str(item.get("generated_code") or "")
                if not code.strip():
                    continue
                code_dir.mkdir(parents=True, exist_ok=True)
                code_path = code_dir / f"item_{index:03d}_final.spec.ts"
                code_path.write_text(code.strip() + "\n", encoding="utf-8")
                item["final_generated_code_path"] = str(code_path)
                latest_code_paths.append(str(code_path))
                action_dsl_text = str(item.get("action_dsl") or item.get("cumulative_action_dsl") or "")
                if action_dsl_text.strip():
                    action_dsl_path = code_dir / f"item_{index:03d}_final.action.json"
                    action_dsl_path.write_text(action_dsl_text.strip() + "\n", encoding="utf-8")
                    item["final_action_dsl_path"] = str(action_dsl_path)
                    latest_action_dsl_paths.append(str(action_dsl_path))
                if bool(item.get("final_success")) and bool(item.get("final_code_verified")):
                    verified_code_paths.append(str(code_path))
                    if action_dsl_text.strip():
                        verified_action_dsl_paths.append(str(action_dsl_path))
            if len(latest_code_paths) == 1:
                result["final_generated_code_path"] = latest_code_paths[0]
                refs["final_generated_code_path"] = latest_code_paths[0]

        result["latest_playwright_code_paths"] = latest_code_paths
        result["verified_playwright_code_paths"] = verified_code_paths
        result["latest_action_dsl_paths"] = latest_action_dsl_paths
        result["verified_action_dsl_paths"] = verified_action_dsl_paths
        result["healing_input_paths"] = healing_input_paths
        result["repair_history_paths"] = repair_history_paths
        result["healing_outcome_paths"] = healing_outcome_paths
        result["repair_episode_paths"] = repair_episode_paths
        result["harness_timeline_paths"] = harness_timeline_paths
        if len(verified_code_paths) == 1:
            result["verified_final_generated_code_path"] = verified_code_paths[0]
            refs["verified_final_generated_code_path"] = verified_code_paths[0]
        if len(verified_action_dsl_paths) == 1:
            result["verified_final_action_dsl_path"] = verified_action_dsl_paths[0]
            refs["verified_final_action_dsl_path"] = verified_action_dsl_paths[0]
        refs["latest_playwright_code_paths"] = latest_code_paths
        refs["verified_playwright_code_paths"] = verified_code_paths
        refs["latest_action_dsl_paths"] = latest_action_dsl_paths
        refs["verified_action_dsl_paths"] = verified_action_dsl_paths
        refs["healing_input_paths"] = healing_input_paths
        refs["repair_history_paths"] = repair_history_paths
        refs["healing_outcome_paths"] = healing_outcome_paths
        refs["repair_episode_paths"] = repair_episode_paths
        refs["harness_timeline_paths"] = harness_timeline_paths
        return refs

    def _write_full_agent_report(
        self,
        *,
        job_id: str,
        result: dict[str, Any],
        include_route_assets: bool = True,
    ) -> Path:
        _ensure_full_agent_healing_outcome(result)
        run_dir = RUNS_DIR / job_id
        run_dir.mkdir(parents=True, exist_ok=True)
        chain_refs = self._write_full_agent_chain_artifacts(
            job_id=job_id,
            result=result,
            run_dir=run_dir,
            include_route_assets=include_route_assets,
        )
        # report.md is the internal developer/maintenance report.  Keep its
        # historical diagnostic detail; remote platform clients are routed to
        # the separately generated public-report.md below.
        display_result = result
        items = display_result.get("items") or []
        execution_mode = str(display_result.get("execution_mode") or "item_runner")
        lines = [
            "# 全自动 Agent 执行报告",
            "",
            f"- 任务 ID：{job_id}",
            f"- 用例 ID：{display_result.get('case_id', '')}",
            f"- 套件 ID：{display_result.get('suite_id', '') or '无'}",
            f"- 本次输入目标：{display_result.get('instruction', '')}",
            f"- 执行模式：{'套件流水线' if execution_mode == 'suite_pipeline' else '逐项执行'}",
            f"- 业务终态：{display_result.get('terminal_status', '')}",
            f"- 总体结论：{'通过' if display_result.get('success', False) else '未通过'}",
            f"- 执行摘要：{display_result.get('summary', '')}",
        ]
        top_public_outcome = display_result.get("healing_outcome") or {}
        if top_public_outcome.get("status") == "SUT_DEFECT":
            lines.extend(
                [
                    f"- 预期：{top_public_outcome.get('expected', [])}",
                    f"- 实际：{top_public_outcome.get('actual', '')}",
                    f"- 业务对象：{top_public_outcome.get('businessObjectId', '')}",
                ]
            )
        elif top_public_outcome.get("status") == "HUMAN_BLOCKED":
            lines.extend(
                [
                    f"- 阻塞类型：{top_public_outcome.get('reason', '')}",
                    f"- 需要人工完成：{top_public_outcome.get('requiredAction', '')}",
                ]
            )
        if display_result.get("failed_stage") or display_result.get("failed_item_id") or display_result.get("failure_reason"):
            lines.extend(
                [
                    f"- 失败阶段：{display_result.get('failed_stage', '') or '-'}",
                    f"- 失败执行项：{display_result.get('failed_item_kind', '') or '-'} {display_result.get('failed_item_id', '') or '-'}",
                    f"- 失败原因：{display_result.get('failure_reason', '') or display_result.get('pipeline_failure_context', '')}",
                ]
            )
        if chain_refs.get("asset_library_path"):
            lines.append(f"- Asset library index: {chain_refs['asset_library_path']}")
        else:
            lines.append("- Agent persistent case/global-node reuse: disabled for this platform-owned run.")
        lines.append(f"- Pipeline chain artifact: {chain_refs['pipeline_chain_path']}")
        auto_saved_asset_ids = list(display_result.get("auto_saved_route_asset_ids") or [])
        if auto_saved_asset_ids:
            lines.append(f"- 自动沉淀全局节点：{', '.join(str(item) for item in auto_saved_asset_ids)}")
        else:
            lines.append("- 自动沉淀全局节点：无。只有 Runner 证明通过的共享路径 route 会自动保存为全局节点，draft 用例不会自动保存。")
        pipeline_triage = display_result.get("pipeline_triage") or {}
        if execution_mode == "suite_pipeline":
            lines.extend(
                [
                    f"- 流水线 Runner：{'通过' if display_result.get('pipeline_runner_success') else '未通过'}",
                    f"- 流水线 Runner 摘要：{display_result.get('pipeline_runner_summary', '')}",
                    f"- 流水线 Runner 报告：{display_result.get('pipeline_runner_report_path', '')}",
                ]
            )
            if display_result.get("pipeline_failure_context"):
                lines.append("- 说明：套件流水线失败不会自动等同于每个拆分项独立失败，未单独执行的项会标记为未执行/被前置流水线阻塞。")
            if pipeline_triage:
                category = str(pipeline_triage.get("category") or "")
                action = str(pipeline_triage.get("recommended_action") or "")
                owner = str(pipeline_triage.get("recommended_owner") or "")
                lines.extend(
                    [
                        f"- 流水线自动失败归因：{_triage_category_zh(category)}（{category}，置信度 {float(pipeline_triage.get('confidence') or 0.0):.2f}）",
                        f"- 流水线推荐处理：{_triage_action_zh(action)}（{action}）；负责人：{_triage_owner_zh(owner)}",
                    ]
                )
        lines.extend(["", "## 执行项"])
        if not items:
            lines.append("- 本次没有可执行项。")
        for index, item in enumerate(items, start=1):
            triage = item.get("triage") or {}
            route_assets = ", ".join(item.get("route_asset_ids") or []) or "无"
            kind = str(item.get("kind") or "case")
            execution_path = str(item.get("execution_path") or "")
            lines.extend(
                [
                    "",
                    f"### {index}. {_full_agent_kind_zh(kind)}：{item.get('item_id') or item.get('case_id')}",
                    "",
                    f"- 用例 ID：{item.get('case_id', '')}",
                    f"- 执行路径：{_full_agent_execution_path_zh(execution_path)}",
                    f"- Reuse role: {item.get('reuse_role', '')}",
                    f"- 复用全局节点：{route_assets}",
                    f"- Nearest parent asset: {item.get('nearest_parent_asset_id', '') or '-'}",
                    f"- 覆盖评分：{float(item.get('coverage_score') or 0.0):.2f}",
                    f"- Planner：{_full_agent_tri_state_zh(item.get('planner_success'))}",
                    f"- Planner 恢复计划：{'已启用' if item.get('planner_recovery_used') else '未启用'}",
                    f"- Generator：{_full_agent_tri_state_zh(item.get('generator_success'))}",
                    f"- 最终结论：{_full_agent_final_outcome_zh(item)}",
                    f"- Runner 摘要：{item.get('runner_summary', '')}",
                    f"- Runner 报告：{item.get('report_path', '')}",
                ]
            )
            if item.get("blocked_by_pipeline_failure"):
                lines.append(f"- 阻塞原因：{item.get('blocked_reason', '')}")
            if item.get("failed_stage") or item.get("failure_reason"):
                lines.append(f"- 阶段失败：{item.get('failed_stage', '') or '-'}")
                lines.append(f"- 失败原因：{item.get('failure_reason', '')}")
            if item.get("pipeline_segment_label"):
                lines.append(f"- 流水线片段：{item.get('pipeline_segment_label')}")
            if item.get("generator_summary") or item.get("generator_error"):
                lines.extend(
                    [
                        f"- Generator 摘要：{item.get('generator_summary', '')}",
                        f"- Generator 错误/动态验证信息：{item.get('generator_error', '')}",
                    ]
                )
            if item.get("planner_retry_attempted"):
                lines.extend(
                    [
                        f"- Planner auto recovery: {_full_agent_tri_state_zh(item.get('planner_retry_success'))}",
                        f"- Planner auto recovery summary: {item.get('planner_retry_summary', '')}",
                        f"- Planner auto recovery error: {item.get('planner_retry_error', '')}",
                    ]
                )
            if item.get("generator_retry_attempted"):
                lines.extend(
                    [
                        f"- Generator 自动恢复：{_full_agent_tri_state_zh(item.get('generator_retry_success'))}",
                        f"- Generator 自动恢复摘要：{item.get('generator_retry_summary', '')}",
                        f"- Generator 自动恢复错误：{item.get('generator_retry_error', '')}",
                    ]
                )
            if item.get("auto_recovery_attempts"):
                lines.append(f"- Automatic recovery cycles: {len(item.get('auto_recovery_attempts') or [])}")
            if item.get("planner_stage_recovery_attempts"):
                lines.append(
                    f"- Planner stage recovery attempts: {len(item.get('planner_stage_recovery_attempts') or [])}"
                )
            if item.get("generator_stage_recovery_attempts"):
                lines.append(
                    f"- Generator stage recovery attempts: {len(item.get('generator_stage_recovery_attempts') or [])}"
                )
            if item.get("auto_recovery_stop_reason"):
                lines.append(f"- Automatic recovery stop reason: {item.get('auto_recovery_stop_reason')}")
            if triage:
                category = str(triage.get("category") or "")
                action = str(triage.get("recommended_action") or "")
                owner = str(triage.get("recommended_owner") or "")
                lines.extend(
                    [
                        f"- 自动失败归因：{_triage_category_zh(category)}（{category}，置信度 {float(triage.get('confidence') or 0.0):.2f}）",
                        f"- 推荐处理：{_triage_action_zh(action)}（{action}）；负责人：{_triage_owner_zh(owner)}",
                    ]
                )
            if item.get("healer_attempted"):
                lines.append(f"- Healer：已运行，结果：{_full_agent_tri_state_zh(item.get('healer_success'))}")
            elif item.get("healer_skip_reason"):
                lines.append(f"- Healer：未运行。原因：{item.get('healer_skip_reason')}")
            if item.get("promoted_asset_id"):
                lines.append(f"- 已沉淀为全局节点：{item.get('promoted_asset_id')}")

        report_path = run_dir / "report.md"
        report_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
        public_result = _sanitize_healing_mapping(result)
        public_outcome = public_result.get("public_outcome") or public_result.get("healing_outcome") or {}
        public_lines = [
            "# 全自动 Agent 执行报告",
            "",
            f"- 任务 ID：{job_id}",
            f"- 用例 ID：{public_result.get('case_id', '')}",
            f"- 套件 ID：{public_result.get('suite_id', '') or '无'}",
            f"- 业务终态：{public_result.get('terminal_status', '')}",
            f"- 执行摘要：{public_result.get('summary', '')}",
        ]
        if isinstance(public_outcome, dict) and public_outcome.get("status") == "SUT_DEFECT":
            public_lines.extend(
                [
                    f"- 预期：{public_outcome.get('expected', [])}",
                    f"- 实际：{public_outcome.get('actual', '')}",
                    f"- 业务对象：{public_outcome.get('businessObjectId', '')}",
                    f"- 证据：{public_outcome.get('evidence', [])}",
                ]
            )
        elif isinstance(public_outcome, dict) and public_outcome.get("status") == "HUMAN_BLOCKED":
            public_lines.extend(
                [
                    f"- 阻塞类型：{public_outcome.get('reason', '')}",
                    f"- 需要人工完成：{public_outcome.get('requiredAction', '')}",
                    f"- 恢复步骤：{public_outcome.get('resumeFromStep', '')}",
                ]
            )
        elif not public_result.get("success"):
            public_failure = _public_platform_failure_message(
                str(result.get("failure_reason") or ""),
                str(result.get("healer_skip_reason") or ""),
            )
            if public_failure:
                public_lines.extend(["", "## 失败说明", f"- {public_failure}"])
        public_items = result.get("items") if isinstance(result, dict) else []
        if isinstance(public_items, list):
            item_failures: list[str] = []
            for index, item in enumerate(public_items, start=1):
                if not isinstance(item, dict) or item.get("final_success") is not False:
                    continue
                item_failure = _public_platform_failure_message(
                    str(item.get("failure_reason") or ""),
                    str(item.get("healer_skip_reason") or ""),
                )
                if item_failure:
                    item_name = str(item.get("item_id") or item.get("case_id") or f"执行项 {index}")
                    item_failures.append(f"- {item_name}：{item_failure}")
            if item_failures:
                public_lines.extend(["", "## 执行项失败说明", *item_failures])
        (run_dir / "public-report.md").write_text(
            "\n".join(public_lines).strip() + "\n",
            encoding="utf-8",
        )
        (run_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        (run_dir / "evidence.json").write_text(
            json.dumps({"items": items, "generated_at": now_iso()}, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        return report_path

    def _run_full_agent_approved_suite(
        self,
        *,
        request: FullAgentRunRequest,
        job_id: str,
        suite: TestSuiteDraft,
        requested_case_id: str,
        architect_success: bool | None,
    ) -> dict[str, Any]:
        if request.suite_pipeline_mode:
            return self._run_full_agent_suite_pipeline(
                request=request,
                job_id=job_id,
                suite=suite,
                requested_case_id=requested_case_id,
                architect_success=architect_success,
            )

        items: list[dict[str, Any]] = []
        runnable_items = self._full_agent_runnable_items(suite, request=request)
        if not runnable_items:
            raise ValueError("Architect 没有产出可安全自动执行的共享路径或草案用例。")
        self._update_job(
            job_id,
            stage="full_agent",
            progress=0.3,
            message=f"Architect 生成 {len(runnable_items)} 个可执行项，全自动开始逐项执行。",
            suite_id=suite.suite_id,
            artifact_refs={"suite_id": suite.suite_id},
        )
        for index, candidate in enumerate(runnable_items, start=1):
            item_case_id = self._full_agent_case_id(
                request=request,
                instruction=str(candidate["instruction"]),
                suite_id=suite.suite_id,
                item_id=str(candidate["item_id"]),
            )
            progress = 0.32 + (index - 1) / max(1, len(runnable_items)) * 0.55
            self._update_job(
                job_id,
                stage="full_agent",
                progress=progress,
                message=f"执行自动项 {index}/{len(runnable_items)}：{_full_agent_kind_zh(str(candidate['kind']))} {candidate['item_id']}。",
                case_id=item_case_id,
                suite_id=suite.suite_id,
            )
            item = self._run_full_agent_item(
                request=request,
                job_id=job_id,
                case_id=item_case_id,
                instruction=str(candidate["instruction"]),
                suite_id=suite.suite_id,
                item_id=str(candidate["item_id"]),
                item_kind=str(candidate["kind"]),
                route_asset_ids=list(candidate.get("route_asset_ids") or []),
                progress_base=progress,
            )
            items.append(item)
            if request.stop_on_failure and not item.get("final_success"):
                self._update_job(
                    job_id,
                    stage="full_agent",
                    progress=min(0.95, progress + 0.05),
                    message="全自动流程已在第一个失败项后停止。",
                    level="warning",
                )
                break

        success = bool(items) and all(bool(item.get("final_success")) for item in items)
        failure_fields = _full_agent_result_failure_fields(items)
        return {
            "case_id": str(items[-1].get("case_id") if items else requested_case_id),
            "instruction": request.instruction,
            "suite_id": suite.suite_id,
            "success": success,
            "summary": (
                f"全自动流程完成 {sum(1 for item in items if item.get('final_success'))}/{len(items)} 个执行项。"
                if items
                else "全自动流程结束，但没有可执行项。"
            ),
            **failure_fields,
            "architect_success": architect_success,
            "items": items,
        }

    def _write_full_agent_report_and_update_job(
        self,
        *,
        job_id: str,
        result: dict[str, Any],
        requested_case_id: str,
        message: str,
        include_route_assets: bool = True,
    ) -> Path:
        report_path = self._write_full_agent_report(
            job_id=job_id,
            result=result,
            include_route_assets=include_route_assets,
        )
        self._update_job(
            job_id,
            stage="report",
            progress=0.98,
            message=_full_agent_completion_message(message, result),
            case_id=str(result.get("case_id") or requested_case_id),
            suite_id=str(result.get("suite_id") or ""),
            artifact_refs=_full_agent_artifact_refs(report_path, result),
        )
        return report_path

    def start_api_document_parser(
        self,
        request: ApiDocumentParserRequest,
    ) -> JobStartResponse:
        return self._start_job(
            kind="api_document_parser",
            work=lambda job_id: self.run_api_document_parser(request, job_id=job_id),
        )

    def run_api_document_parser(
        self,
        request: ApiDocumentParserRequest,
        *,
        job_id: str = "",
    ):
        if job_id:
            self._update_job(
                job_id,
                stage="api_document_parser",
                progress=0.2,
                message="API Document Parser is extracting endpoints and schemas.",
            )
        result = parse_api_document(request.document, operation_ids=request.operation_ids)
        if job_id:
            self._update_job(
                job_id,
                stage="api_document_parser",
                progress=0.95,
                message=f"API Document Parser found {len(result.operations)} operation(s).",
                artifact_refs={"api_operation_count": len(result.operations)},
            )
        return result

    def start_api_planner(self, request: ApiPlannerRequest) -> JobStartResponse:
        return self._start_job(
            kind="api_planner",
            work=lambda job_id: self.run_api_planner(request, job_id=job_id),
        )

    def run_api_planner(self, request: ApiPlannerRequest, *, job_id: str = ""):
        if job_id:
            self._update_job(
                job_id,
                stage="api_planner",
                progress=0.2,
                message="API Planner is creating positive, negative, boundary and auth scenarios.",
            )
        result = _run_async(
            Planner(APIPlanningStrategy()).run(
                document=request.document,
                instruction=request.instruction,
                operation_ids=request.operation_ids,
                max_scenarios=request.max_scenarios,
            ),
            cancel_event=self._cancel_event_for(job_id),
        )
        self._raise_if_cancelled(job_id)
        if job_id:
            self._update_job(
                job_id,
                stage="api_planner",
                progress=0.95,
                message=f"API Planner produced {len(result.scenarios)} scenario(s).",
                artifact_refs={"api_scenario_count": len(result.scenarios)},
            )
        return result

    def start_karate_generator(self, request: KarateGeneratorRequest) -> JobStartResponse:
        return self._start_job(
            kind="karate_generator",
            work=lambda job_id: self.run_karate_generator(request, job_id=job_id),
        )

    def run_karate_generator(self, request: KarateGeneratorRequest, *, job_id: str = ""):
        if job_id:
            self._update_job(
                job_id,
                stage="karate_generator",
                progress=0.2,
                message="Karate Generator is producing a platform-native .feature file.",
            )
        result = _run_async(
            Generator(KarateGenerationStrategy()).run(
                plan=ApiPlanResult.model_validate(request.plan),
                suite_name=request.suite_name,
            ),
            cancel_event=self._cancel_event_for(job_id),
        )
        self._raise_if_cancelled(job_id)
        if job_id:
            self._update_job(
                job_id,
                stage="karate_generator",
                progress=0.95,
                message="Karate Generator finished.",
                artifact_refs={"api_scenario_count": result.scenario_count},
            )
        return result

    def start_api_failure_analyzer(
        self,
        request: ApiFailureAnalyzerRequest,
    ) -> JobStartResponse:
        return self._start_job(
            kind="api_failure_analyzer",
            work=lambda job_id: self.run_api_failure_analyzer(request, job_id=job_id),
        )

    def run_api_failure_analyzer(
        self,
        request: ApiFailureAnalyzerRequest,
        *,
        job_id: str = "",
    ):
        if job_id:
            self._update_job(
                job_id,
                stage="api_failure_analyzer",
                progress=0.3,
                message="API Failure Analyzer is classifying status, body, schema and service evidence.",
            )
        result = FailureAnalyzer(APIFailureAnalysisStrategy()).analyze(
            success=request.success,
            stdout=request.stdout,
            stderr=request.stderr,
            error=request.error,
            runner=request.runner,
        )
        if job_id:
            self._update_job(
                job_id,
                stage="api_failure_analyzer",
                progress=0.95,
                message=f"API failure category: {result.category}.",
                artifact_refs={
                    "api_failure_category": result.category,
                    "api_failure_owner": result.owner,
                },
            )
        return result

    def start_api_auto(self, request: ApiAutoRequest) -> JobStartResponse:
        return self._start_job(
            kind="api_auto",
            case_id=request.case_id,
            work=lambda job_id: self.run_api_auto(request, job_id=job_id),
        )

    def run_api_auto(self, request: ApiAutoRequest, *, job_id: str = "") -> dict[str, Any]:
        parsed = self.run_api_document_parser(
            ApiDocumentParserRequest(
                document=request.document,
                operation_ids=request.operation_ids,
            ),
            job_id=job_id,
        )
        if not parsed.success:
            return {"success": False, "failed_stage": "api_document_parser", "parser": parsed.model_dump()}
        plan = self.run_api_planner(
            ApiPlannerRequest(
                document=request.document,
                instruction=request.instruction,
                operation_ids=request.operation_ids,
                max_scenarios=request.max_scenarios,
            ),
            job_id=job_id,
        )
        if not plan.success:
            return {"success": False, "failed_stage": "api_planner", "plan": plan.model_dump()}
        generation = self.run_karate_generator(
            KarateGeneratorRequest(plan=plan.model_dump(), suite_name=request.suite_name),
            job_id=job_id,
        )
        return {
            "success": generation.success,
            "failed_stage": "" if generation.success else "karate_generator",
            "parser": parsed.model_dump(),
            "plan": plan.model_dump(),
            "generation": generation.model_dump(),
            "execution_owner": "agentic-test-platform",
            "next_step": "Save the .feature as a karate-api version and run it with the platform Karate Runner.",
        }

    def start_full_agent_run(
        self,
        request: FullAgentRunRequest,
        *,
        owner_client_id: str = "",
    ) -> JobStartResponse:
        if request.closed_loop_required and not (
            request.case_id.strip() or request.platform_case_id.strip()
        ):
            raise ValueError(
                "Auto 只运行已经存在的单个用例；需要拆分时请先使用独立的用例拆分功能。"
            )
        if request.platform_writeback_required and not request.platform_ephemeral:
            request = request.model_copy(update={"platform_ephemeral": True})
        case_id = self._case_id_for_request(
            instruction=request.instruction,
            initial_url=request.initial_url,
            case_id=request.case_id,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_case_id=request.platform_case_id,
        )
        self._ensure_case_state(
            case_id=case_id,
            instruction=request.instruction,
            initial_url=request.initial_url,
            llm_provider=request.llm_provider,
            llm_model=request.llm_model,
            platform_project_id=request.platform_project_id,
            platform_suite_id=request.platform_suite_id,
            platform_scenario_id=request.platform_scenario_id,
            platform_case_id=request.platform_case_id,
            platform_writeback_case_id=request.platform_writeback_case_id,
            platform_writeback_enabled=request.platform_writeback_enabled,
        )
        if (request.platform_writeback_enabled or request.platform_writeback_required) and request.case_id != case_id:
            request = request.model_copy(update={"case_id": case_id})
        work = (
            (lambda job_id: self._run_platform_full_agent_job(request, job_id=job_id))
            if request.platform_writeback_required
            else (lambda job_id: self._run_full_agent_job(request, job_id=job_id))
        )
        return self._start_job(
            kind="full_agent",
            case_id=case_id,
            work=work,
            owner_client_id=owner_client_id,
        )

    @staticmethod
    def _verified_full_agent_source(result: dict[str, Any]) -> str:
        if not bool(result.get("success")):
            return ""
        if (
            str(result.get("execution_mode") or "") == "suite_pipeline"
            and bool(result.get("pipeline_code_verified"))
        ):
            source = str(result.get("pipeline_generated_code") or "")
            if source.strip():
                return source

        verified = [
            str(item.get("generated_code") or "")
            for item in list(result.get("items") or [])
            if isinstance(item, dict)
            and bool(item.get("final_success"))
            and bool(item.get("final_code_verified"))
            and str(item.get("generated_code") or "").strip()
        ]
        if len(verified) == 1:
            return verified[0]
        if len(verified) > 1:
            raise RuntimeError(
                "Auto produced multiple independently verified specs but no verified cumulative pipeline spec."
            )
        return ""

    @staticmethod
    def _platform_case_identity(payload: dict[str, Any]) -> tuple[str, str, str]:
        project = payload.get("project") if isinstance(payload.get("project"), dict) else {}
        case = payload.get("case") if isinstance(payload.get("case"), dict) else {}
        project_id = str(project.get("id") or "").strip()
        description = str(case.get("description") or "").strip()
        name = str(case.get("name") or "").strip()
        return project_id, description, name

    @staticmethod
    def _platform_case_type(payload: dict[str, Any]) -> str:
        case = payload.get("case") if isinstance(payload.get("case"), dict) else {}
        # Older platform fixtures predate caseType and represent Playwright UI
        # cases. Keeping that default preserves the existing integration path.
        case_type = str(case.get("caseType") or "playwright-ui").strip()
        if case_type not in {"playwright-ui", "karate-api"}:
            raise RuntimeError(f"Unsupported platform case type: {case_type or 'missing'}")
        return case_type

    @staticmethod
    def _platform_case_latest_version(payload: dict[str, Any]) -> tuple[str, str]:
        latest = payload.get("latestVersion") if isinstance(payload.get("latestVersion"), dict) else {}
        return (
            str(latest.get("id") or "").strip(),
            str(latest.get("content") or ""),
        )

    @staticmethod
    def _platform_ui_source_readback_matches(
        latest: dict[str, Any],
        *,
        version_id: str,
        source: str,
    ) -> bool:
        """Accept the compact platform editor view when its runtime hash matches.

        The platform can persist an Agent helper bundle as an immutable shared
        asset, so ``latestVersion.content`` is intentionally no longer the
        self-contained source that was submitted here.  Older platforms do not
        return a runtime hash, and retain the exact-content fallback.
        """
        if str(latest.get("id") or "").strip() != version_id:
            return False
        runtime_hash = str(latest.get("runtimeContentSha256") or "").strip().lower()
        if runtime_hash:
            expected_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
            return runtime_hash == expected_hash
        return str(latest.get("content") or "") == source

    @staticmethod
    def _get_platform_case_payload(
        gateway: PlatformGateway,
        *,
        case_id: str,
        project_id: str = "",
    ) -> dict[str, Any]:
        get_case = getattr(gateway, "get_case", None)
        try:
            if callable(get_case):
                return _run_async(get_case(case_id=case_id))
            return _run_async(gateway.get_ui_case(case_id=case_id))
        except Exception as formal_error:
            get_workbench_case = getattr(gateway, "get_workbench_case", None)
            if not project_id.strip() or not callable(get_workbench_case):
                raise
            try:
                return _run_async(
                    get_workbench_case(
                        project_id=project_id,
                        case_id=case_id,
                    )
                )
            except Exception:
                raise formal_error

    @staticmethod
    def _save_platform_source_payload(
        gateway: PlatformGateway,
        *,
        case_id: str,
        source: str,
        change_summary: str,
    ) -> dict[str, Any]:
        save_case_source = getattr(gateway, "save_case_source", None)
        if callable(save_case_source):
            return _run_async(
                save_case_source(
                    case_id=case_id,
                    source=source,
                    change_summary=change_summary,
                )
            )
        return _run_async(
            gateway.save_ui_case_source(
                case_id=case_id,
                source=source,
                change_summary=change_summary,
            )
        )

    @staticmethod
    def _matching_platform_ui_case_reference(
        gateway: PlatformGateway,
        *,
        project_id: str,
        case_name: str,
    ) -> tuple[str, str]:
        try:
            payload = _run_async(gateway.get_project_structure(project_id=project_id))
        except Exception:
            return "", ""
        product_lines = payload.get("productLines") or payload.get("tree") or []
        normalized_name = case_name.strip().casefold()
        for product_line in product_lines:
            if not isinstance(product_line, dict):
                continue
            for scenario in product_line.get("scenarios") or []:
                if not isinstance(scenario, dict):
                    continue
                for test_case in scenario.get("cases") or []:
                    if not isinstance(test_case, dict):
                        continue
                    if str(test_case.get("caseType") or "") != "playwright-ui":
                        continue
                    candidate_name = str(test_case.get("name") or "").strip()
                    if candidate_name.casefold() == normalized_name:
                        return str(test_case.get("id") or "").strip(), candidate_name
        return "", ""

    @staticmethod
    def _remove_transient_path(path: Path, *, root: Path, remove_top_level: bool) -> None:
        try:
            resolved_root = root.resolve()
            resolved = path.resolve()
            relative = resolved.relative_to(resolved_root)
        except (OSError, ValueError):
            return
        if not relative.parts:
            return
        target = resolved_root / relative.parts[0] if remove_top_level else resolved
        try:
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink(missing_ok=True)
        except OSError:
            return

    def _cleanup_platform_transient_result(
        self,
        result: dict[str, Any],
        *,
        job_id: str,
        initial_url: str,
    ) -> dict[str, Any]:
        """Remove local business artifacts after authoritative platform delivery."""
        case_ids = {
            str(result.get("case_id") or "").strip(),
            *{
                str(item.get("case_id") or "").strip()
                for item in list(result.get("items") or [])
                if isinstance(item, dict)
            },
        }
        case_ids.discard("")
        run_paths: set[Path] = {RUNS_DIR / job_id}
        spec_paths: set[Path] = set()
        output_paths: set[Path] = set()
        for case_id in case_ids:
            spec_paths.add(GENERATED_TEST_DIR / _safe_spec_name(case_id))
            output_stem = _safe_spec_name(case_id).removesuffix(".spec.ts")
            output_paths.update(TEST_RESULTS_DIR.glob(f"*-{output_stem}"))
            state = load_case_state(case_id)
            if state:
                if state.report_path:
                    run_paths.add(Path(state.report_path))
                for run_id in state.run_ids:
                    if run_id:
                        run_paths.add(RUNS_DIR / run_id)
                runner_result = state.runner_result if isinstance(state.runner_result, dict) else {}
                if runner_result.get("spec_path"):
                    spec_paths.add(Path(str(runner_result["spec_path"])))
                if runner_result.get("output_dir"):
                    output_paths.add(Path(str(runner_result["output_dir"])))
            self._remove_transient_path(
                _service_store.case_state_path(case_id).parent,
                root=_service_store.CASE_STATE_DIR,
                remove_top_level=True,
            )

        suite_id = str(result.get("suite_id") or "").strip()
        if suite_id:
            self._remove_transient_path(
                suite_dir_for(suite_id),
                root=suite_dir_for(suite_id).parent,
                remove_top_level=True,
            )
        for path in run_paths:
            self._remove_transient_path(path, root=RUNS_DIR, remove_top_level=True)
        for path in output_paths:
            self._remove_transient_path(path, root=TEST_RESULTS_DIR, remove_top_level=True)
        for path in spec_paths:
            self._remove_transient_path(path, root=GENERATED_TEST_DIR, remove_top_level=False)

        large_fields = {
            "pipeline_action_dsl",
            "pipeline_generated_code",
            "pipeline_failure_context",
            "pipeline_action_dsl_path",
            "pipeline_generated_code_path",
            "pipeline_failure_context_path",
            "pipeline_chain_path",
            "asset_library_path",
            "final_generated_code_path",
            "latest_playwright_code_paths",
            "verified_playwright_code_paths",
        }
        for field_name in large_fields:
            result.pop(field_name, None)
        for item in list(result.get("items") or []):
            if not isinstance(item, dict):
                continue
            for field_name in (
                "plan_markdown",
                "action_dsl",
                "generated_code",
                "report_path",
                "final_generated_code_path",
                "final_action_dsl_path",
            ):
                item.pop(field_name, None)
        result["agent_transient_state_cleaned"] = True

        job = load_job_state(job_id)
        if job:
            raw_failure = str(job.error or result.get("failure_reason") or "")
            if raw_failure:
                for item in list(result.get("items") or []):
                    if not isinstance(item, dict):
                        continue
                    execution_audit = dict(item.get("execution_audit") or {})
                    execution_audit["raw_runner_failure"] = raw_failure
                    item["execution_audit"] = execution_audit
            safe_refs = {
                key: value
                for key, value in job.artifact_refs.items()
                if key.startswith("platform_")
                or key.startswith("browser_")
                or key in {
                    "mcp_client_id",
                    "failed_stage",
                    "failed_item_kind",
                    "failed_item_id",
                    "generator_live_verification_requested",
                    "planner_live_observed",
                    "planner_recovery_used",
                    "route_asset_ids",
                    "route_asset_reuse_mode",
                    "route_asset_auth_tail_adapted",
                }
            }
            save_job_state(
                job.model_copy(
                    update={
                        "artifact_refs": safe_refs,
                        # Keep the structured Runner evidence when converting
                        # the transient child job to a public platform view.
                        # Calling the formatter without raw_failure silently
                        # collapsed every unknown/locator failure to the old
                        # generic message.
                        "error": _public_platform_failure_message(raw_failure) if raw_failure else "",
                        "events": [
                            record.model_copy(
                                update={"message": _public_platform_failure_message(raw_failure)}
                            )
                            if raw_failure
                            and any(
                                marker in str(record.message)
                                for marker in ("Runner exit code", "StructuredRunnerError", "Runner stdout tail")
                            )
                            else record
                            for record in job.events
                        ],
                    }
                )
            )
        return result

    def _run_platform_full_agent_job(
        self,
        request: FullAgentRunRequest,
        *,
        job_id: str,
    ) -> dict[str, Any]:
        try:
            return self._run_platform_full_agent_job_core(request, job_id=job_id)
        except Exception:
            if request.platform_ephemeral:
                job = load_job_state(job_id)
                self._cleanup_platform_transient_result(
                    {
                        "case_id": str(job.case_id if job else request.case_id),
                        "suite_id": str(job.suite_id if job else ""),
                        "instruction": request.instruction,
                        "items": [],
                    },
                    job_id=job_id,
                    initial_url=request.initial_url or "",
                )
            raise

    @staticmethod
    def _api_document_from_instruction(instruction: str) -> dict[str, Any]:
        match = re.search(
            r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/[^\s,;]*)",
            instruction,
            flags=re.I,
        )
        if not match:
            raise RuntimeError(
                "A new karate-api case needs OpenAPI input through the API tools, "
                "or a case description containing an endpoint such as `GET /api/orders/{id}`. "
                "If the requirement describes browser login, page navigation, clicks, or forms, "
                "create or select a playwright-ui case instead."
            )
        method = match.group(1).lower()
        path = match.group(2).rstrip(".。") or "/"
        request_body = (
            {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "additionalProperties": True}
                    }
                },
            }
            if method in {"post", "put", "patch"}
            else None
        )
        operation: dict[str, Any] = {
            "operationId": f"{method}_{re.sub(r'[^a-zA-Z0-9]+', '_', path).strip('_') or 'root'}",
            "summary": instruction.strip()[:500],
            "responses": {
                "200": {
                    "description": "Successful response",
                    "content": {
                        "application/json": {
                            "schema": {"type": "object", "additionalProperties": True}
                        }
                    },
                }
            },
        }
        if request_body:
            operation["requestBody"] = request_body
        return {
            "openapi": "3.0.0",
            "info": {"title": "Platform API case", "version": "1.0"},
            "paths": {path: {method: operation}},
        }

    def _run_platform_karate_api_case(
        self,
        request: FullAgentRunRequest,
        *,
        job_id: str,
        gateway: PlatformGateway,
        case_payload: dict[str, Any],
        platform_case_id: str,
        project_id: str,
        instruction: str,
        runtime: Any,
        force_generation: bool,
    ) -> dict[str, Any]:
        """Generate or validate Karate source and delegate execution to the platform."""

        self._raise_if_cancelled(job_id)
        version_id, source = self._platform_case_latest_version(case_payload)
        source_origin = "existing_version"
        generated = False
        result: dict[str, Any] = {
            "success": True,
            "summary": "Platform Karate API source is ready for native execution.",
            "execution_mode": "platform_karate_api",
            "case_id": request.case_id,
            "instruction": instruction,
            "case_type": "karate-api",
            "items": [],
        }

        if source.strip() and not force_generation:
            validation_error = validate_karate_feature_source(source)
            if validation_error:
                result.update(
                    {
                        "success": False,
                        "failed_stage": "api_validation",
                        "failure_reason": validation_error,
                        "platform_delivery": {
                            "saved": bool(version_id),
                            "executed": False,
                            "platform_case_id": platform_case_id,
                            "reason": validation_error,
                        },
                    }
                )
                return result
            self._update_job(
                job_id,
                stage="api_validation",
                progress=0.35,
                message="Existing platform Karate source passed the structural contract.",
            )
        else:
            source_origin = "agent_generated"
            document = self._api_document_from_instruction(instruction)
            self._update_job(
                job_id,
                stage="api_planner",
                progress=0.2,
                message="API Planner is creating endpoint scenarios without browser exploration.",
            )
            plan = _run_async(
                Planner(APIPlanningStrategy()).run(
                    document=document,
                    instruction=instruction,
                    operation_ids=[],
                    max_scenarios=12,
                ),
                cancel_event=self._cancel_event_for(job_id),
            )
            if not plan.success:
                result.update(
                    {
                        "success": False,
                        "failed_stage": "api_planner",
                        "failure_reason": plan.error or "API Planner produced no scenarios.",
                    }
                )
                return result
            self._update_job(
                job_id,
                stage="karate_generator",
                progress=0.45,
                message="Karate Generator is creating a platform-native .feature file.",
            )
            generation = _run_async(
                Generator(KarateGenerationStrategy()).run(
                    plan=plan,
                    suite_name=instruction.splitlines()[0][:160] or "Platform Karate API case",
                ),
                cancel_event=self._cancel_event_for(job_id),
            )
            if not generation.success or not generation.source.strip():
                result.update(
                    {
                        "success": False,
                        "failed_stage": "karate_generator",
                        "failure_reason": generation.error or "Karate Generator returned no source.",
                    }
                )
                return result
            source = generation.source
            generated = True
            save_payload = self._save_platform_source_payload(
                gateway,
                case_id=platform_case_id,
                source=source,
                change_summary=f"Agent Karate generation ({job_id})",
            )
            version = save_payload.get("version") if isinstance(save_payload.get("version"), dict) else {}
            version_id = str(version.get("id") or "").strip()
            if not version_id:
                raise RuntimeError("Platform Karate source save returned no case version ID.")
            readback = self._get_platform_case_payload(
                gateway,
                case_id=platform_case_id,
                project_id=project_id,
            )
            readback_version_id, readback_source = self._platform_case_latest_version(readback)
            if readback_version_id != version_id or readback_source != source:
                raise RuntimeError("Platform readback did not match the exact Karate version saved.")

        if not version_id:
            raise RuntimeError("Karate API case has no persisted version to execute.")
        delivery: dict[str, Any] = {
            "saved": True,
            "executed": False,
            "platform_project_id": project_id,
            "platform_case_id": platform_case_id,
            "platform_case_type": "karate-api",
            "platform_case_version_id": version_id,
            "platform_environment_id": runtime.environment_id,
            "platform_account_id": runtime.account_id,
            "source_readback_verified": True,
            "source_origin": source_origin,
            "agent_generated": generated,
        }
        if request.platform_execute_after_writeback:
            readiness_payload = _run_async(
                gateway.verify_runtime_readiness(
                    project_id=project_id,
                    environment_id=runtime.environment_id,
                    case_id=platform_case_id,
                    case_version_id=version_id,
                    account_id=runtime.account_id,
                )
            )
            readiness = readiness_payload.get("readiness") if isinstance(readiness_payload.get("readiness"), dict) else {}
            delivery["readiness_status"] = str(readiness.get("status") or "")
            if delivery["readiness_status"] != "ready":
                delivery["reason"] = str(readiness.get("message") or "Platform readiness verification failed.")
                result.update(
                    {
                        "success": False,
                        "failed_stage": "platform_readiness",
                        "failure_reason": delivery["reason"],
                    }
                )
            else:
                run_payload = _run_async(
                    gateway.start_case_run(
                        case_id=platform_case_id,
                        environment_id=runtime.environment_id,
                        case_version_id=version_id,
                        account_id=runtime.account_id,
                    )
                )
                run = run_payload.get("run") if isinstance(run_payload.get("run"), dict) else {}
                run_id = str(run.get("id") or "").strip()
                if not run_id:
                    raise RuntimeError("Platform Karate API run returned no run ID.")
                report_payload = _run_async(gateway.get_case_run(run_id=run_id))
                report = report_payload.get("run") if isinstance(report_payload.get("run"), dict) else {}
                run_status = str(report.get("status") or run.get("status") or "")
                run_summary = str(report.get("summary") or run.get("summary") or "")
                delivery.update(
                    {
                        "executed": True,
                        "platform_run_id": run_id,
                        "platform_run_status": run_status,
                        "platform_run_summary": run_summary,
                        "platform_report_persisted": True,
                    }
                )
                result["summary"] = run_summary or f"Platform Karate API run status: {run_status}"
                if run_status != "passed":
                    failure_analysis = FailureAnalyzer(APIFailureAnalysisStrategy()).analyze(
                        success=False,
                        error=run_summary or f"Platform run status: {run_status}",
                        runner=report or run,
                    )
                    delivery["api_failure_analysis"] = failure_analysis.model_dump()
                    analyzed_reason = failure_analysis.summary or run_summary
                    result.update(
                        {
                            "success": False,
                            "failed_stage": "api_failure_analyzer",
                            "summary": analyzed_reason,
                            "failure_reason": analyzed_reason or f"Platform run status: {run_status}",
                            "api_failure_analysis": failure_analysis.model_dump(),
                        }
                    )

        result["platform_delivery"] = delivery
        self._update_job(
            job_id,
            stage="platform_report",
            progress=0.99,
            message="Karate source and the native Karate run report were handled by the platform.",
            artifact_refs={
                "platform_case_id": platform_case_id,
                "platform_case_type": "karate-api",
                "platform_case_version_id": version_id,
                "platform_run_id": delivery.get("platform_run_id", ""),
                "platform_run_status": delivery.get("platform_run_status", ""),
                "platform_report_persisted": delivery.get("platform_report_persisted", False),
                "api_failure_category": (
                    (delivery.get("api_failure_analysis") or {}).get("category", "")
                    if isinstance(delivery.get("api_failure_analysis"), dict)
                    else ""
                ),
            },
        )
        return result

    def _run_platform_full_agent_job_core(
        self,
        request: FullAgentRunRequest,
        *,
        job_id: str,
    ) -> dict[str, Any]:
        """Run Auto with platform-owned input, then archive through platform APIs."""
        gateway = PlatformHTTPGateway.from_environment(
            target_id=request.platform_target_id,
            base_url=request.platform_base_url,
        )
        platform_case_id = (
            request.platform_writeback_case_id.strip()
            or request.platform_case_id.strip()
        )
        if not platform_case_id:
            raise ValueError("platform_writeback_required requires a platform case ID.")

        case_payload = self._get_platform_case_payload(
            gateway,
            case_id=platform_case_id,
            project_id=request.platform_project_id,
        )
        case_project_id, case_description, case_name = self._platform_case_identity(case_payload)
        case_type = self._platform_case_type(case_payload)
        project_id = request.platform_project_id.strip() or case_project_id
        if not project_id:
            raise RuntimeError("The platform case response did not identify its project.")
        if request.platform_project_id.strip() and case_project_id and project_id != case_project_id:
            raise RuntimeError("The selected platform case does not belong to platform_project_id.")

        force_karate_generation = bool(request.instruction.strip())
        instruction = request.instruction.strip() or case_description or case_name
        if not instruction:
            raise RuntimeError("The platform case has no test instruction or description.")
        # The platform composes description, preconditions, steps, and expected
        # results into one immutable instruction. Validate that complete text
        # before resolving runtime credentials or entering Planner/Generator/
        # Runner/Healer. Model infrastructure is not allowed to become a new
        # terminal dependency: if every configured validation provider is
        # temporarily unavailable, the unchanged instruction still flows into
        # Planner/Generator and the immutable Manifest/final Runner gates.
        try:
            definition_check = _run_async(
                detect_case_definition_conflicts(
                    instruction=instruction,
                    llm_provider=request.llm_provider,
                    llm_model=request.llm_model,
                ),
                cancel_event=self._cancel_event_for(job_id),
            )
        except JobCancelledError:
            raise
        except Exception as exc:
            validation_detail = redact_sensitive_text(str(exc)).strip()
            definition_check = CaseDefinitionConflictCheck(has_conflict=False)
            self._update_job(
                job_id,
                stage="case_definition_validation_recovery",
                progress=0.01,
                message=(
                    "用例定义模型校验暂时不可用；系统已保留完整用例约束，并自动转交 "
                    "Planner、Generator、不可变 Manifest 与 Runner 继续交叉验证。"
                ),
                level="warning",
                artifact_refs={
                    "platform_project_id": project_id,
                    "platform_case_id": platform_case_id,
                    "platform_case_type": case_type,
                    "case_definition_validation": "deferred_to_pipeline",
                    "case_definition_validation_recovery_reason": (
                        validation_detail or "模型校验服务不可用。"
                    ),
                },
            )

        if definition_check.has_conflict:
            definition_conflicts = [
                conflict.model_dump(mode="json")
                for conflict in definition_check.conflicts
            ]
            conflict_detail = format_case_definition_conflicts(definition_check)
            instruction = prioritize_case_definition_instruction(instruction, definition_check)
            self._update_job(
                job_id,
                stage="case_definition_priority",
                progress=0.012,
                message=(
                    "检测到用例定义存在冲突；已按步骤和预期优先、描述次要的策略继续进入 Auto。"
                ),
                level="warning",
                artifact_refs={
                    "platform_project_id": project_id,
                    "platform_case_id": platform_case_id,
                    "platform_case_type": case_type,
                    "case_definition_validation": "conflict_resolved_by_priority",
                    "case_definition_execution_policy": "steps_and_expected_over_description",
                    "case_definition_conflict_detail": conflict_detail,
                    "definition_conflicts": definition_conflicts,
                },
            )

        redirected_from_case_id = ""
        case_version_id, case_source = self._platform_case_latest_version(case_payload)
        if (
            case_type == "karate-api"
            and not case_version_id
            and not case_source.strip()
            and _looks_like_ui_only_instruction(instruction)
        ):
            ui_case_id, ui_case_name = self._matching_platform_ui_case_reference(
                gateway,
                project_id=project_id,
                case_name=case_name,
            )
            if not ui_case_id:
                raise RuntimeError(
                    "Platform case type mismatch: this empty case is karate-api, but its requirement "
                    "describes browser login or page navigation. Create or select a playwright-ui "
                    "case with the same requirement."
                )
            redirected_from_case_id = platform_case_id
            platform_case_id = ui_case_id
            case_payload = self._get_platform_case_payload(
                gateway,
                case_id=platform_case_id,
                project_id=project_id,
            )
            redirected_project_id, _, redirected_case_name = self._platform_case_identity(case_payload)
            case_type = self._platform_case_type(case_payload)
            if case_type != "playwright-ui" or (
                redirected_project_id and redirected_project_id != project_id
            ):
                raise RuntimeError("The matched replacement case is not a Playwright UI case in this project.")
            request = request.model_copy(
                update={
                    "platform_case_id": platform_case_id,
                    "platform_writeback_case_id": platform_case_id,
                }
            )
            self._update_job(
                job_id,
                stage="test_type_resolution",
                progress=0.01,
                message=(
                    "Agent recognized a UI workflow stored in an empty Karate shell and redirected "
                    f"it to the existing Playwright UI case: {redirected_case_name}."
                ),
                artifact_refs={
                    "platform_case_redirected_from": redirected_from_case_id,
                    "platform_case_id": platform_case_id,
                    "platform_case_type": case_type,
                },
            )

        generation_context = request.generation_context
        if (
            generation_context.direct_parent_case_versions
            and not generation_context.target_case_in_graph
        ):
            raise RuntimeError(
                "MCP generation_context contains direct parents but does not bind the target to the case graph."
            )
        if generation_context.target_case_in_graph:
            if generation_context.target_platform_case_id != platform_case_id:
                raise RuntimeError(
                    "MCP generation_context target does not match platform_case_id."
                )
            parent_versions = generation_context.direct_parent_case_versions
            self._update_job(
                job_id,
                stage="generation_context",
                progress=0.015,
                message=(
                    "Pinned direct-parent case versions from the project graph for "
                    "Planner/Generator read-only context."
                ),
                artifact_refs={
                    "platform_case_graph_updated_at": (
                        generation_context.project_case_graph_updated_at
                    ),
                    "platform_graph_target_case_id": platform_case_id,
                    "platform_graph_target_case_in_graph": True,
                    "platform_direct_parent_case_ids": [
                        item.platform_case_id for item in parent_versions
                    ],
                    "platform_direct_parent_case_version_ids": [
                        item.platform_case_version_id for item in parent_versions
                    ],
                },
            )
        explicit_target_url = _explicit_target_url_from_instruction(instruction)

        runtime = _run_async(
            gateway.resolve_runtime_context(
                project_id=project_id,
                environment_id=request.platform_environment_id,
                account_id=request.platform_account_id,
                target_url=explicit_target_url,
            )
        )

        internal_request = request.model_copy(
            update={
                "instruction": instruction,
                "initial_url": runtime.base_url,
                "platform_project_id": project_id,
                "platform_case_id": platform_case_id,
                "generation_context": generation_context,
                # Final delivery is authoritative.  Generator-stage writeback
                # would persist unhealed or Runner-unverified source.
                "platform_writeback_enabled": False,
                "platform_auto_resolve": False,
                "platform_writeback_required": False,
            }
        )
        effective_runtime_env = effective_runtime_credentials(runtime.runtime_env)
        runtime_field_names = sorted(effective_runtime_env)
        captcha_source = (
            "platform"
            if runtime.runtime_env.get("TEST_CAPTCHA")
            else "agent_fixed_fallback"
            if effective_runtime_env.get("TEST_CAPTCHA")
            else "none"
        )
        self._update_job(
            job_id,
            stage="platform_runtime",
            progress=0.02,
            message="Platform environment and account were resolved for this Auto run.",
            artifact_refs={
                "platform_project_id": project_id,
                "platform_case_id": platform_case_id,
                "platform_case_type": case_type,
                "platform_environment_id": runtime.environment_id,
                "platform_account_id": runtime.account_id,
                "platform_runtime_base_url": runtime.base_url,
                "platform_requested_environment_id": runtime.requested_environment_id,
                "platform_runtime_environment_id": runtime.environment_id,
                "platform_runtime_target_url_from_instruction": explicit_target_url,
                "platform_runtime_environment_overridden_by_target_url": runtime.environment_overridden_by_target_url,
                "platform_runtime_auth_strategy": effective_runtime_env.get(
                    "TEST_AUTH_STRATEGY",
                    "none",
                ),
                "platform_runtime_fields": runtime_field_names,
                "platform_runtime_has_username": bool(effective_runtime_env.get("TEST_USERNAME")),
                "platform_runtime_has_password": bool(effective_runtime_env.get("TEST_PASSWORD")),
                "platform_runtime_has_captcha": bool(effective_runtime_env.get("TEST_CAPTCHA")),
                "platform_runtime_captcha_source": captcha_source,
            },
        )

        if case_type == "karate-api":
            return self._run_platform_karate_api_case(
                request,
                job_id=job_id,
                gateway=gateway,
                case_payload=case_payload,
                platform_case_id=platform_case_id,
                project_id=project_id,
                instruction=instruction,
                runtime=runtime,
                force_generation=force_karate_generation,
            )

        if case_type != "playwright-ui":
            raise RuntimeError(
                "Agent Auto supports playwright-ui and karate-api."
            )

        with scoped_runtime_credentials(effective_runtime_env):
            result = self._run_full_agent_job(internal_request, job_id=job_id)

        if not bool(result.get("success")):
            result["platform_delivery"] = {
                "saved": False,
                "executed": False,
                "platform_case_id": platform_case_id,
                "reason": "Local Auto verification failed; unverified source was not saved to the platform.",
                "platform_case_redirected_from": redirected_from_case_id,
            }
            return (
                self._cleanup_platform_transient_result(
                    result,
                    job_id=job_id,
                    initial_url=runtime.base_url,
                )
                if request.platform_ephemeral
                else result
            )

        verified_source = self._verified_full_agent_source(result)
        if not verified_source.strip():
            raise RuntimeError("Auto completed without a Runner-verified final Playwright source.")
        platform_source = to_platform_playwright_source(
            verified_source,
            runtime_values=effective_runtime_env,
        )
        change_summary = f"Agent Auto verified delivery ({job_id})"
        save_definition = getattr(gateway, "save_ui_case_definition", None)
        case_record = case_payload.get("case") if isinstance(case_payload.get("case"), dict) else {}
        existing_steps = case_record.get("steps") if isinstance(case_record, dict) else []
        final_item = next(
            (
                item
                for item in list(result.get("items") or [])
                if isinstance(item, dict) and item.get("final_success") is True
            ),
            {},
        )
        report_action_dsl = str(
            final_item.get("action_dsl")
            or result.get("pipeline_action_dsl")
            or result.get("action_dsl")
            or ""
        )
        report_steps = _action_dsl_report_steps(report_action_dsl)
        if callable(save_definition) and report_steps and _platform_structured_steps_need_refresh(existing_steps):
            try:
                save_payload = _run_async(
                    save_definition(
                        case_id=platform_case_id,
                        source=platform_source,
                        change_summary=change_summary,
                        name=str(case_record.get("name") or case_name),
                        description=str(case_record.get("description") or case_description),
                        precondition=(
                            str(case_record.get("precondition"))
                            if "precondition" in case_record
                            else None
                        ),
                        steps=report_steps,
                        precondition_asset_version_id=(
                            str(case_record.get("preconditionAssetVersionId")).strip() or None
                            if case_record.get("preconditionAssetVersionId") is not None
                            else None
                        ),
                        case_type=str(case_record.get("caseType") or case_type),
                        auth_mode=str(case_record.get("authMode") or "self_managed"),
                    )
                )
            except Exception as exc:
                self._update_job(
                    job_id,
                    stage="platform_report",
                    progress=0.985,
                    message=(
                        "平台结构化步骤写回未成功，回退到源码版本保存；"
                        f"原始原因：{type(exc).__name__}: {exc}"
                    ),
                    level="warning",
                    artifact_refs={"platform_report_steps_writeback_error": str(exc)},
                )
                save_payload = _run_async(
                    gateway.save_ui_case_source(
                        case_id=platform_case_id,
                        source=platform_source,
                        change_summary=change_summary,
                    )
                )
        else:
            save_payload = _run_async(
                gateway.save_ui_case_source(
                    case_id=platform_case_id,
                    source=platform_source,
                    change_summary=change_summary,
                )
            )
        version = save_payload.get("version") if isinstance(save_payload.get("version"), dict) else {}
        version_id = str(version.get("id") or "").strip()
        if not version_id:
            raise RuntimeError("Platform version save returned no case version ID.")

        readback = _run_async(gateway.get_ui_case(case_id=platform_case_id))
        latest = readback.get("latestVersion") if isinstance(readback.get("latestVersion"), dict) else {}
        if not self._platform_ui_source_readback_matches(
            latest,
            version_id=version_id,
            source=platform_source,
        ):
            raise RuntimeError("Platform readback did not match the exact source version just saved.")

        delivery: dict[str, Any] = {
            "saved": True,
            "executed": False,
            "platform_project_id": project_id,
            "platform_case_id": platform_case_id,
            "platform_case_version_id": version_id,
            "platform_environment_id": runtime.environment_id,
            "platform_account_id": runtime.account_id,
            "source_readback_verified": True,
            "platform_case_redirected_from": redirected_from_case_id,
            "structured_report_steps": report_steps,
        }
        if request.platform_execute_after_writeback:
            readiness_payload = _run_async(
                gateway.verify_runtime_readiness(
                    project_id=project_id,
                    environment_id=runtime.environment_id,
                    case_id=platform_case_id,
                    case_version_id=version_id,
                    account_id=runtime.account_id,
                )
            )
            readiness = (
                readiness_payload.get("readiness")
                if isinstance(readiness_payload.get("readiness"), dict)
                else {}
            )
            delivery["readiness_status"] = str(readiness.get("status") or "")
            if delivery["readiness_status"] != "ready":
                delivery["reason"] = str(readiness.get("message") or "Platform readiness verification failed.")
                result["success"] = False
                result["terminal_status"] = "INTERNAL_AUTOMATION_FAILURE"
                result["failed_stage"] = "platform_readiness"
                result["failure_reason"] = delivery["reason"]
            else:
                run_payload = _run_async(
                    gateway.start_case_run(
                        case_id=platform_case_id,
                        environment_id=runtime.environment_id,
                        case_version_id=version_id,
                        account_id=runtime.account_id,
                    )
                )
                run = run_payload.get("run") if isinstance(run_payload.get("run"), dict) else {}
                run_id = str(run.get("id") or "").strip()
                if not run_id:
                    raise RuntimeError("Platform case run returned no run ID.")
                report_payload = _run_async(gateway.get_case_run(run_id=run_id))
                report = report_payload.get("run") if isinstance(report_payload.get("run"), dict) else {}
                run_status = str(report.get("status") or run.get("status") or "")
                delivery.update(
                    {
                        "executed": True,
                        "platform_run_id": run_id,
                        "platform_run_status": run_status,
                        "platform_run_summary": str(report.get("summary") or run.get("summary") or ""),
                        "platform_report_persisted": True,
                    }
                )
                if run_status != "passed":
                    failure_detail = _platform_run_failure_detail(
                        report,
                        delivery["platform_run_summary"] or f"Platform run status: {run_status}",
                    )
                    delivery["platform_run_failure_detail"] = failure_detail
                    result["success"] = False
                    result["terminal_status"] = "INTERNAL_AUTOMATION_FAILURE"
                    result["failed_stage"] = "platform_runner"
                    result["failure_reason"] = failure_detail

        result["platform_delivery"] = delivery
        self._update_job(
            job_id,
            stage="platform_report",
            progress=0.99,
            message="Verified source and the native Playwright run report were saved by the platform.",
            artifact_refs={
                "platform_case_id": platform_case_id,
                "platform_case_version_id": version_id,
                "platform_run_id": delivery.get("platform_run_id", ""),
                "platform_run_status": delivery.get("platform_run_status", ""),
                "platform_report_persisted": delivery.get("platform_report_persisted", False),
            },
        )
        return (
            self._cleanup_platform_transient_result(
                result,
                job_id=job_id,
                initial_url=runtime.base_url,
            )
            if request.platform_ephemeral
            else result
        )

    def start_platform_batch_run(
        self,
        request: PlatformBatchRunRequest,
        *,
        owner_client_id: str = "",
    ) -> JobStartResponse:
        return self._start_job(
            kind="platform_batch",
            work=lambda job_id: self._run_platform_batch_job(request, job_id=job_id),
            owner_client_id=owner_client_id,
        )

    def _run_platform_batch_job(
        self,
        request: PlatformBatchRunRequest,
        *,
        job_id: str,
    ) -> dict[str, Any]:
        """Execute platform cases sequentially without nesting executor futures."""
        total = len(request.cases)
        case_results: list[dict[str, Any]] = []
        parent_job = load_job_state(job_id)
        owner_client_id = (
            str(parent_job.artifact_refs.get("mcp_client_id") or "").strip()
            if parent_job and isinstance(parent_job.artifact_refs, dict)
            else ""
        )
        for index, item in enumerate(request.cases, start=1):
            self._update_job(
                job_id,
                stage="platform_batch",
                progress=max(0.02, (index - 1) / total),
                message=f"Starting platform Auto case {index}/{total}.",
                artifact_refs={
                    "platform_batch_total": total,
                    **browser_visibility_snapshot(request.browser_headless),
                },
            )
            child_id = new_job_id("platform_case")
            save_job_state(
                JobState(
                    job_id=child_id,
                    kind="platform_case",
                    status="running",
                    current_stage="platform_runtime",
                    case_id=item.case_id,
                    artifact_refs={
                        **({"mcp_client_id": owner_client_id} if owner_client_id else {}),
                        "platform_batch_parent_job_id": job_id,
                        **browser_visibility_snapshot(request.browser_headless),
                    },
                    events=[event("platform_case", f"Batch case {index}/{total} started.")],
                    started_at=now_iso(),
                )
            )
            self._platform_batch_parents[child_id] = (job_id, index, total)
            self._register_cancel_event(child_id, self._cancel_event_for(job_id))
            refreshed_parent = load_job_state(job_id)
            existing_child_ids = list(
                refreshed_parent.artifact_refs.get("platform_batch_child_job_ids") or []
            ) if refreshed_parent else []
            if child_id not in existing_child_ids:
                existing_child_ids.append(child_id)
            self._update_job(
                job_id,
                artifact_refs={
                    "platform_current_child_job_id": child_id,
                    "platform_batch_child_job_ids": existing_child_ids,
                },
            )
            child_request = FullAgentRunRequest(
                instruction=item.instruction,
                # A platform case ID is only unique inside its own platform.
                # Keep the Agent's temporary state job-scoped so independently
                # deployed clients can never share stale case state.
                case_id=f"{child_id}_local",
                platform_project_id=request.platform_project_id,
                platform_case_id=item.platform_case_id,
                platform_writeback_case_id=item.platform_case_id,
                platform_target_id=request.platform_target_id,
                platform_base_url=request.platform_base_url,
                platform_environment_id=request.platform_environment_id,
                platform_account_id=request.platform_account_id,
                platform_writeback_required=True,
                platform_execute_after_writeback=True,
                platform_ephemeral=True,
                generation_context=item.generation_context,
                llm_provider=request.llm_provider,
                llm_model=request.llm_model,
                browser_headless=request.browser_headless,
                generator_live_verify=False,
                auto_heal=request.auto_heal,
                closed_loop_required=False,
                closed_loop_max_elapsed_seconds=request.recovery_max_elapsed_seconds,
                auto_recovery_max_cycles=request.auto_recovery_max_cycles,
                recovery_max_proposals_per_failure=request.recovery_max_proposals_per_failure,
                recovery_max_stagnant_failures=request.recovery_max_stagnant_failures,
                unknown_failure_policy=request.unknown_failure_policy or "single_diagnostic_heal",
                allow_full_spec_regeneration=request.allow_full_spec_regeneration,
                max_auto_items=request.max_auto_items,
                stop_on_failure=True,
                suite_pipeline_mode=request.suite_pipeline_mode,
                require_architect_approval=False,
                allow_planner_recovery_fallback=request.allow_planner_recovery_fallback,
                max_permission_mode=request.max_permission_mode,
                allow_security_challenges=request.allow_security_challenges,
            )
            try:
                self._raise_if_cancelled(child_id)
                child_result = self._run_platform_full_agent_job(child_request, job_id=child_id)
                case_success = bool(child_result.get("success"))
                delivery = (
                    child_result.get("platform_delivery")
                    if isinstance(child_result.get("platform_delivery"), dict)
                    else {}
                )
                raw_failure_reason = str(child_result.get("failure_reason") or "")
                child_failed_stage = str(child_result.get("failed_stage") or "")
                recovery_audit = _platform_case_recovery_audit(child_result)
                terminal_status = str(child_result.get("terminal_status") or "")
                failure_category = str(child_result.get("failure_category") or "")
                definition_gate_failure = (
                    failure_category in {
                        "case_definition_conflict",
                        "case_definition_validation_failed",
                    }
                    or terminal_status
                    in {
                        "CASE_DEFINITION_CONFLICT",
                        "CASE_DEFINITION_VALIDATION_FAILED",
                    }
                )
                definition_validation_failure = (
                    failure_category == "case_definition_validation_failed"
                    or terminal_status == "CASE_DEFINITION_VALIDATION_FAILED"
                )
                if not case_success and terminal_status == "PASSED":
                    terminal_status = "INTERNAL_AUTOMATION_FAILURE"
                healing_outcome = (
                    dict(child_result.get("healing_outcome") or {})
                    if isinstance(child_result.get("healing_outcome"), dict)
                    else {}
                )
                if definition_validation_failure:
                    # Action-coverage validation is an Agent implementation
                    # gate, not a tester-facing business result.  Keep the
                    # detailed gap in the local child audit only; platform
                    # clients receive the same generic internal outcome used
                    # for other pre-Runner automation failures.
                    public_summary = _INTERNAL_AUTOMATION_MESSAGE
                    public_failure_reason = _INTERNAL_AUTOMATION_MESSAGE
                    terminal_status = "INTERNAL_AUTOMATION_FAILURE"
                    failure_category = "internal_automation_failure"
                    recovery_audit = {
                        **recovery_audit,
                        "healer_skip_reason": "",
                        "auto_recovery_stop_reason": "",
                    }
                elif definition_gate_failure:
                    public_summary = str(child_result.get("summary") or "当前用例未进入执行链路。")
                    public_failure_reason = raw_failure_reason
                elif terminal_status == "SUT_DEFECT":
                    public_summary = "目标系统的实际结果不符合测试预期。"
                    public_failure_reason = _public_sut_defect_message(
                        healing_outcome,
                        raw_failure_reason,
                    )
                elif terminal_status == "HUMAN_BLOCKED":
                    public_summary = str(
                        healing_outcome.get("summary")
                        or "当前用例需要人工完成系统无法代替的前置操作。"
                    )
                    public_failure_reason = str(
                        healing_outcome.get("requiredAction")
                        or healing_outcome.get("summary")
                        or raw_failure_reason
                    )
                else:
                    public_summary = str(child_result.get("summary") or "")
                    public_failure_reason = (
                        format_agent_failure_message(
                            raw_failure_reason,
                            failed_stage=child_failed_stage,
                            failure_category=failure_category,
                            terminal_status=terminal_status,
                            healer_skip_reason=str(recovery_audit.get("healer_skip_reason") or ""),
                        )
                        if child_failed_stage and child_failed_stage.casefold() != "runner"
                        else _public_platform_failure_message(
                            raw_failure_reason,
                            str(recovery_audit.get("healer_skip_reason") or ""),
                        )
                    )
                public_failed_stage = (
                    "INTERNAL_AUTOMATION_FAILURE"
                    if definition_validation_failure
                    else child_failed_stage
                    if child_failed_stage
                    in {
                        "platform_readiness",
                        "platform_runner",
                        "api_failure_analyzer",
                        "case_definition_conflict",
                        "case_definition_validation",
                        "Planner",
                        "Generator",
                        "Healer",
                    }
                    else terminal_status or "INTERNAL_AUTOMATION_FAILURE"
                )
                safe_result = {
                    "platform_case_id": item.platform_case_id,
                    "job_id": child_id,
                    "success": case_success,
                    "case_type": str(
                        child_result.get("case_type")
                        or delivery.get("platform_case_type")
                        or "playwright-ui"
                    ),
                    "summary": public_summary,
                    "terminal_status": terminal_status or ("PASSED" if case_success else ""),
                    "failed_stage": "" if case_success else public_failed_stage,
                    "failure_reason": "" if case_success else public_failure_reason,
                    "platform_case_version_id": str(delivery.get("platform_case_version_id") or ""),
                    "platform_run_id": str(delivery.get("platform_run_id") or ""),
                    "platform_run_status": str(delivery.get("platform_run_status") or ""),
                    "platform_report_persisted": bool(delivery.get("platform_report_persisted")),
                    # Platform cases clean up local implementation artifacts, but
                    # retain a compact, user-visible recovery audit.
                    **recovery_audit,
                }
                if failure_category:
                    safe_result["failure_category"] = failure_category
                definition_conflicts = child_result.get("definition_conflicts")
                if isinstance(definition_conflicts, list):
                    safe_result["definition_conflicts"] = definition_conflicts
                if not case_success and not definition_validation_failure:
                    execution_audit = dict(safe_result.get("execution_audit") or {})
                    execution_audit["raw_runner_failure"] = str(child_result.get("failure_reason") or "")
                    safe_result["execution_audit"] = execution_audit
                target_failure = target_http_failure_details(raw_failure_reason)
                if target_failure:
                    safe_result.update(
                        {
                            "summary": target_http_failure_summary_zh(raw_failure_reason),
                            "failure_reason": target_http_failure_message_zh(raw_failure_reason),
                            "failure_category": "target_environment_http_error",
                            "target_http_status": target_failure.get("status"),
                            "retryable_after_environment_recovery": True,
                        }
                    )
                safe_result = _append_public_failure_solutions(
                    safe_result,
                    default_stage=str(safe_result.get("failed_stage") or child_result.get("failed_stage") or "platform_batch"),
                )
                case_results.append(safe_result)
                self._update_job(
                    child_id,
                    status="completed",
                    progress=1.0,
                    message="Platform batch child completed.",
                    result=safe_result,
                    error="" if case_success else public_failure_reason,
                )
            except JobCancelledError:
                reason = self._cancellation_reason(child_id, self._cancellation_reason(job_id))
                self._mark_job_cancelled(child_id, reason=reason)
                raise
            except Exception as exc:
                message = f"{type(exc).__name__}: {exc}"
                safe_result = {
                    "platform_case_id": item.platform_case_id,
                    "job_id": child_id,
                    "success": False,
                    "case_type": "unknown",
                    "summary": "Platform Auto case failed.",
                    "failed_stage": "platform_delivery",
                    "failure_reason": message,
                    "platform_case_version_id": "",
                    "platform_run_id": "",
                    "platform_run_status": "",
                    "platform_report_persisted": False,
                }
                case_results.append(safe_result)
                self._update_job(
                    child_id,
                    status="failed",
                    progress=1.0,
                    message=message,
                    level="error",
                    error=message,
                    result=safe_result,
                )
            finally:
                self._platform_batch_parents.pop(child_id, None)


            self._update_job(
                job_id,
                stage="platform_batch",
                progress=index / total,
                message=f"Finished platform Auto case {index}/{total}.",
                level="info" if case_results[-1]["success"] else "error",
                # Publish completed child outcomes while the parent is still
                # running. The platform renders per-case failures from this
                # contract; withholding it until the whole batch finishes
                # makes the UI fall back to an unactionable generic message.
                result={
                    "success": False,
                    "summary": f"Platform batch Auto processed {len(case_results)}/{total} cases.",
                    "total": total,
                    "executed": len(case_results),
                    "passed": sum(1 for result in case_results if result["success"]),
                    "failed": sum(1 for result in case_results if not result["success"]),
                    "stopped_early": False,
                    "cases": list(case_results),
                },
                artifact_refs={
                    "platform_batch_child_job_ids": [result["job_id"] for result in case_results],
                    "platform_run_ids": [
                        result["platform_run_id"]
                        for result in case_results
                        if result["platform_run_id"]
                    ],
                },
            )
            definition_conflict = (
                case_results[-1].get("failure_category") == "case_definition_conflict"
                or case_results[-1].get("terminal_status") == "CASE_DEFINITION_CONFLICT"
            )
            if request.stop_on_failure and not case_results[-1]["success"] and not definition_conflict:
                break

        passed = sum(1 for item in case_results if item["success"])
        success = len(case_results) == total and passed == total
        batch_summary = f"Platform batch Auto completed {passed}/{total} cases successfully."
        if (
            not success
            and len(case_results) == 1
            and case_results[0].get("failure_category") == "target_environment_http_error"
        ):
            batch_summary = str(case_results[0].get("summary") or batch_summary)
        return {
            "success": success,
            "summary": batch_summary,
            "total": total,
            "executed": len(case_results),
            "passed": passed,
            "failed": len(case_results) - passed,
            "stopped_early": len(case_results) < total,
            "cases": case_results,
        }

    def _run_full_agent_job(self, request: FullAgentRunRequest, *, job_id: str) -> dict[str, Any]:
        platform_target: PlatformTarget | None = None
        platform_warning = ""
        try:
            request, platform_target = self._resolve_platform_target_for_full_run(request)
        except Exception as exc:
            platform_warning = (
                "Platform target resolution failed; the local full Agent run will continue: "
                f"{type(exc).__name__}: {exc}"
            )
            request = request.model_copy(update={"platform_writeback_enabled": False})
        requested_case_id = self._full_agent_case_id(
            request=request,
            instruction=request.instruction,
            fallback_case_id=request.case_id,
        )
        self._update_job(
            job_id,
            stage="full_agent",
            progress=0.03,
            message=(
                "全自动 Agent 正在准备平台隔离上下文，并判断是否需要 Planner/Generator。"
                if request.platform_ephemeral
                else "全自动 Agent 正在选择全局节点，并判断是否需要 Planner/Generator。"
            ),
            case_id=requested_case_id,
        )
        if platform_target is not None:
            self._ensure_case_state(
                case_id=requested_case_id,
                instruction=request.instruction,
                initial_url=request.initial_url,
                llm_provider=request.llm_provider,
                llm_model=request.llm_model,
                platform_project_id=request.platform_project_id,
                platform_scenario_id=request.platform_scenario_id,
                platform_writeback_enabled=True,
            )
            self._update_job(
                job_id,
                message=(
                    "已自动匹配平台目标："
                    f"{platform_target.project_name} / {platform_target.product_line_name} / "
                    f"{platform_target.scenario_name}。"
                ),
                artifact_refs={
                    "platform_project_id": platform_target.project_id,
                    "platform_scenario_id": platform_target.scenario_id,
                },
            )
        elif platform_warning:
            self._update_job(
                job_id,
                message=platform_warning,
                level="warning",
                artifact_refs={"platform_writeback_error": platform_warning},
            )

        direct_flow = (
            None
            if request.platform_ephemeral
            else self._select_route_asset_flow(
                instruction=request.instruction,
                goal_instruction=request.instruction,
                initial_url=request.initial_url,
                match_limit=request.route_asset_match_limit,
                direct_reuse_min_score=request.direct_reuse_min_score,
            )
        )
        direct_contract_gaps = (
            _instruction_action_contract_gaps(
                request.instruction,
                str((direct_flow or {}).get("setup_action_dsl") or ""),
            )
            if direct_flow and direct_flow.get("can_run_direct")
            else []
        )
        if direct_contract_gaps:
            self._update_job(
                job_id,
                stage="route_assets",
                progress=0.1,
                message=(
                    "Direct route-asset reuse was rejected because it omitted explicit actions from the full goal: "
                    + ", ".join(direct_contract_gaps)
                ),
                level="warning",
                case_id=requested_case_id,
                artifact_refs={"direct_route_contract_gaps": direct_contract_gaps},
            )
            direct_flow = None
        items: list[dict[str, Any]] = []
        if (
            request.closed_loop_required
            and (request.platform_case_id or request.case_id)
        ) or (request.platform_ephemeral and request.platform_case_id):
            self._update_job(
                job_id,
                stage="full_agent",
                progress=0.14,
                message=(
                    "平台已提供单个用例边界；跳过 Architect 拆分，按原用例执行 "
                    "Planner -> Generator -> Runner/Healer。"
                ),
                case_id=requested_case_id,
                artifact_refs={"platform_execution_mode": "single_case"},
            )
            item = self._run_full_agent_item(
                request=request,
                job_id=job_id,
                case_id=requested_case_id,
                instruction=request.instruction,
                item_kind="case",
                progress_base=0.18,
                force_planner_generator=True,
            )
            items.append(item)
            success = bool(item.get("final_success"))
            result = {
                "case_id": requested_case_id,
                "instruction": request.instruction,
                "suite_id": "",
                "success": success,
                "summary": "平台单用例 Auto 已完成。" if success else "平台单用例 Auto 未通过。",
                **_full_agent_result_failure_fields(items),
                "architect_success": None,
                "execution_mode": "platform_single_case",
                "closed_loop_rounds": item.get("closed_loop_rounds"),
                "closed_loop_stop_reason": item.get("closed_loop_stop_reason"),
                "closed_loop_elapsed_seconds": item.get("closed_loop_elapsed_seconds"),
                "items": items,
            }
            self._write_full_agent_report_and_update_job(
                job_id=job_id,
                result=result,
                requested_case_id=requested_case_id,
                message="平台单用例全自动报告已生成。",
                include_route_assets=False,
            )
            return result
        if direct_flow and direct_flow.get("can_run_direct"):
            self._update_job(
                job_id,
                stage="route_assets",
                progress=0.12,
                message="已找到完整覆盖当前目标的全局节点；跳过 Architect、Planner 和 Generator，直接运行完整 Runner。",
                case_id=requested_case_id,
                artifact_refs={"route_asset_ids": direct_flow.get("asset_ids") or []},
            )
            item = self._run_full_agent_item(
                request=request,
                job_id=job_id,
                case_id=requested_case_id,
                instruction=request.instruction,
                item_kind="direct_case",
                route_asset_ids=list(direct_flow.get("asset_ids") or []),
                progress_base=0.18,
            )
            items.append(item)
            success = all(bool(item.get("final_success")) for item in items)
            failure_fields = _full_agent_result_failure_fields(items)
            result = {
                "case_id": requested_case_id,
                "instruction": request.instruction,
                "suite_id": "",
                "success": success,
                "summary": "全自动流程直接复用全局节点资产执行 Runner。",
                **failure_fields,
                "architect_success": None,
                "items": items,
            }
            report_path = self._write_full_agent_report(
                job_id=job_id,
                result=result,
                include_route_assets=not request.platform_ephemeral,
            )
            self._update_job(
                job_id,
                stage="report",
                progress=0.98,
                message=_full_agent_completion_message("全自动总报告已生成。", result),
                case_id=requested_case_id,
                artifact_refs=_full_agent_artifact_refs(report_path, result),
            )
            return result

        self._update_job(
            job_id,
            stage="architect",
            progress=0.14,
            message="未找到能完整覆盖当前总目标的全局节点，开始运行 Architect 拆分目标。",
        )
        architect = self.run_architect(
            ArchitectRequest(
                instruction=request.instruction,
                initial_url=request.initial_url,
                llm_provider=request.llm_provider,
                llm_model=request.llm_model,
                case_id=request.case_id,
                platform_project_id=request.platform_project_id,
                platform_suite_id=request.platform_suite_id,
                platform_case_id=request.platform_case_id,
                max_drafts=request.max_drafts,
                max_permission_mode=request.max_permission_mode,
                isolated_context=request.platform_ephemeral,
            ),
            job_id=job_id,
        )
        suite = architect.suite
        if not suite:
            saved_suite = load_suite_draft(request.initial_url, request.instruction)
            if (
                not request.platform_ephemeral
                and saved_suite
                and self._full_agent_runnable_items(saved_suite, request=request)
            ):
                suite = saved_suite
                self._update_job(
                    job_id,
                    stage="architect",
                    progress=0.3,
                    message=(
                        "Architect did not return a new suite; Auto reused the exact saved suite structure for the "
                        "same URL and requirement instead of degrading a stateful workflow to one case."
                    ),
                    level="warning",
                    case_id=requested_case_id,
                    suite_id=suite.suite_id,
                    artifact_refs={"suite_id": suite.suite_id, "architect_suite_reused": True},
                )
            elif _instruction_requires_suite_contract(request.instruction):
                failure_reason = (
                    architect.error
                    or "Architect did not return a suite for a multi-stage stateful requirement."
                )
                result = {
                    "case_id": requested_case_id,
                    "instruction": request.instruction,
                    "suite_id": "",
                    "success": False,
                    "summary": (
                        "Architect could not produce or recover a suite contract; Auto stopped before Planner to "
                        "prevent a partial single-case false PASS."
                    ),
                    "failed_stage": "Architect",
                    "failed_item_kind": "suite",
                    "failed_item_id": "",
                    "failure_reason": failure_reason,
                    "architect_success": False,
                    "execution_mode": "suite_contract_required",
                    "items": [],
                }
                self._write_full_agent_report_and_update_job(
                    job_id=job_id,
                result=result,
                requested_case_id=requested_case_id,
                message="Architect suite contract was unavailable; partial single-case execution was rejected.",
                include_route_assets=not request.platform_ephemeral,
            )
                return result
        if not suite:
            self._update_job(
                job_id,
                stage="full_agent",
                progress=0.32,
                message="Architect 未返回套件，退回单用例 Planner -> Generator -> Runner 流程。",
                case_id=requested_case_id,
            )
            item = self._run_full_agent_item(
                request=request,
                job_id=job_id,
                case_id=requested_case_id,
                instruction=request.instruction,
                item_kind="case",
                progress_base=0.34,
            )
            items.append(item)
        else:
            if request.require_architect_approval:
                suite_payload = suite.model_dump()
                request_payload = request.model_dump()
                result = {
                    "job_status": "waiting_approval",
                    "current_stage": "architect_review",
                    "progress": 0.28,
                    "message": "Architect 拆分已完成，等待人工编辑/审批后继续。",
                    "case_id": requested_case_id,
                    "instruction": request.instruction,
                    "suite_id": suite.suite_id,
                    "success": None,
                    "summary": "等待人工确认 Architect 拆分结果。",
                    "architect_success": architect.success,
                    "approval_required": True,
                    "approval_status": "pending",
                    "full_agent_request": request_payload,
                    "suite": suite_payload,
                    "suite_summary": self._suite_review_summary(suite),
                    "items": [],
                }
                self._update_job(
                    job_id,
                    stage="architect_review",
                    progress=0.28,
                    message="Architect 拆分已完成，等待人工编辑/审批后继续。",
                    case_id=requested_case_id,
                    suite_id=suite.suite_id,
                    artifact_refs={
                        "suite_id": suite.suite_id,
                        "approval_required": True,
                        "approval_status": "pending",
                        "full_agent_request": request_payload,
                    },
                )
                return result
            result = self._run_full_agent_approved_suite(
                request=request,
                job_id=job_id,
                suite=suite,
                requested_case_id=requested_case_id,
                architect_success=architect.success,
            )
            self._write_full_agent_report_and_update_job(
                job_id=job_id,
                result=result,
                requested_case_id=requested_case_id,
                message="全自动套件流水线报告已生成。" if request.suite_pipeline_mode else "全自动总报告已生成。",
                include_route_assets=not request.platform_ephemeral,
            )
            return result

        success = bool(items) and all(bool(item.get("final_success")) for item in items)
        failure_fields = _full_agent_result_failure_fields(items)
        result = {
            "case_id": str(items[-1].get("case_id") if items else requested_case_id),
            "instruction": request.instruction,
            "suite_id": architect.suite_id if "architect" in locals() else "",
            "success": success,
            "summary": (
                f"全自动流程完成 {sum(1 for item in items if item.get('final_success'))}/{len(items)} 个执行项。"
                if items
                else "全自动流程结束，但没有可执行项。"
            ),
            **failure_fields,
            "architect_success": architect.success if "architect" in locals() else None,
            "items": items,
        }
        report_path = self._write_full_agent_report(
            job_id=job_id,
            result=result,
            include_route_assets=not request.platform_ephemeral,
        )
        self._update_job(
            job_id,
            stage="report",
            progress=0.98,
            message=_full_agent_completion_message("全自动总报告已生成。", result),
            case_id=str(result.get("case_id") or requested_case_id),
            suite_id=str(result.get("suite_id") or ""),
            artifact_refs=_full_agent_artifact_refs(report_path, result),
        )
        return result

    def continue_full_agent_run(self, request: FullAgentContinueRequest) -> JobStartResponse:
        job = self.get_job_status(request.job_id, include_large_artifacts=True)
        if job.kind != "full_agent":
            raise ValueError(f"Job {request.job_id} is not a full_agent job.")
        if job.status != "waiting_approval":
            raise ValueError(f"Job {request.job_id} is not waiting for Architect approval.")

        refs = job.artifact_refs or {}
        result_payload = job.result or {}
        suite_id = request.suite_id or str(result_payload.get("suite_id") or refs.get("suite_id") or job.suite_id or "")
        if not suite_id:
            raise ValueError("No suite_id is available for continuing this full Agent job.")
        suite = load_suite_by_id(suite_id)
        if not suite:
            raise ValueError(f"Suite not found: {suite_id}")

        raw_request = result_payload.get("full_agent_request") or refs.get("full_agent_request") or {}
        if not isinstance(raw_request, dict):
            raise ValueError("Waiting job does not contain a reusable full_agent_request payload.")
        full_request = FullAgentRunRequest.model_validate(raw_request)
        request_updates: dict[str, Any] = {"require_architect_approval": False}
        if request.max_permission_mode is not None:
            request_updates["max_permission_mode"] = request.max_permission_mode
        full_request = full_request.model_copy(update=request_updates)
        requested_case_id = str(
            result_payload.get("case_id")
            or job.case_id
            or self._full_agent_case_id(
                request=full_request,
                instruction=full_request.instruction,
                fallback_case_id=full_request.case_id,
            )
        )

        architect_success = result_payload.get("architect_success")
        if architect_success is not None:
            architect_success = bool(architect_success)

        self._register_cancel_event(request.job_id)

        def runner() -> dict[str, Any]:
            self._update_job(
                request.job_id,
                status="running",
                stage="full_agent",
                progress=max(float(job.progress or 0.0), 0.3),
                message="人工确认已通过，继续执行全自动流程。",
                case_id=requested_case_id,
                suite_id=suite_id,
                artifact_refs={"approval_status": "approved"},
            )
            try:
                with runtime_execution_guard():
                    self._raise_if_cancelled(request.job_id)
                    approved_suite = (
                        self._approve_suite(
                            SuiteApprovalRequest(
                                suite_id=suite_id,
                                max_permission_mode=full_request.max_permission_mode,
                            )
                        )
                        if request.approve_suite
                        else (load_suite_by_id(suite_id) or suite)
                    )
                    result = self._run_full_agent_approved_suite(
                        request=full_request,
                        job_id=request.job_id,
                        suite=approved_suite,
                        requested_case_id=requested_case_id,
                        architect_success=architect_success,
                    )
                    self._raise_if_cancelled(request.job_id)
                result.update(
                    {
                        "approval_required": True,
                        "approval_status": "approved",
                        "approved_suite_id": approved_suite.suite_id,
                        "full_agent_request": full_request.model_dump(),
                        "suite_summary": self._suite_review_summary(approved_suite),
                    }
                )
                self._write_full_agent_report_and_update_job(
                    job_id=request.job_id,
                    result=result,
                    requested_case_id=requested_case_id,
                    message="全自动套件流水线报告已生成。" if full_request.suite_pipeline_mode else "全自动总报告已生成。",
                    include_route_assets=not full_request.platform_ephemeral,
                )
                self._update_job(
                    request.job_id,
                    status="completed",
                    progress=1.0,
                    message="Job completed.",
                    result=result,
                    case_id=str(result.get("case_id") or requested_case_id),
                    suite_id=str(result.get("suite_id") or suite_id),
                    artifact_refs={"approval_status": "approved"},
                    error="",
                )
                return result
            except Exception as exc:
                if isinstance(exc, JobCancelledError) or self._cancel_requested(request.job_id):
                    current = load_job_state(request.job_id)
                    current_result = current.result if current and isinstance(current.result, dict) else {}
                    reason = str(
                        current_result.get("cancellation_reason")
                        or "\u4efb\u52a1\u5df2\u7531\u7528\u6237\u505c\u6b62\u3002"
                    )
                    cancelled = self._mark_job_cancelled(request.job_id, reason=reason)
                    return cancelled.result or {}
                self._update_job(
                    request.job_id,
                    status="failed",
                    progress=1.0,
                    message=f"Job failed: {type(exc).__name__}: {exc}",
                    level="error",
                    error=f"{type(exc).__name__}: {exc}",
                    case_id=requested_case_id,
                    suite_id=suite_id,
                )
                raise

        self._futures[request.job_id] = self._executor.submit(runner)
        return JobStartResponse(
            job_id=request.job_id,
            status="running",
            case_id=requested_case_id,
            suite_id=suite_id,
            message="Architect 拆分已批准，继续执行全自动流程。",
        )

    def get_case_state(self, case_id: str) -> CaseState:
        state = load_case_state(case_id)
        if not state:
            raise ValueError(f"Case state not found: {case_id}")
        return state

    def _audit_completed_suite_job_view(self, state: JobState) -> JobState:
        """Re-evaluate legacy suite PASS results without mutating persisted history."""

        result = state.result
        if (
            state.kind != "full_agent"
            or state.status != "completed"
            or not isinstance(result, dict)
            or not result.get("success")
            or result.get("execution_mode") != "suite_pipeline"
        ):
            return state

        suite_id = str(result.get("suite_id") or state.suite_id or "")
        suite = load_suite_by_id(suite_id) if suite_id else None
        if not suite:
            return state

        action_dsl = str(result.get("pipeline_action_dsl") or "")
        if not action_dsl.strip():
            action_dsl_path = str(
                result.get("pipeline_action_dsl_path")
                or state.artifact_refs.get("pipeline_action_dsl_path")
                or ""
            )
            if action_dsl_path:
                candidate = Path(action_dsl_path)
                try:
                    if candidate.is_file():
                        action_dsl = candidate.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    action_dsl = ""
        if not action_dsl.strip():
            return state

        runnable_items = [
            {
                "kind": str(item.get("kind") or ""),
                "item_id": str(item.get("item_id") or ""),
                "instruction": str(item.get("instruction") or ""),
            }
            for item in list(result.get("items") or [])
            if isinstance(item, dict)
            and str(item.get("kind") or "") in {"route", "draft"}
            and str(item.get("item_id") or "").strip()
        ]
        if not runnable_items:
            request_payload = result.get("full_agent_request")
            if not isinstance(request_payload, dict):
                request_payload = state.artifact_refs.get("full_agent_request")
            try:
                request = FullAgentRunRequest.model_validate(request_payload or {})
            except (TypeError, ValueError):
                return state
            runnable_items = self._full_agent_runnable_items(suite, request=request)

        gaps = _suite_pipeline_contract_gaps(suite, runnable_items, action_dsl)
        if not gaps:
            return state

        audit_reason = (
            "Historical suite contract re-audit rejected the stored PASS because the final cumulative "
            "Action DSL omits required Architect stages. The original Runner result is preserved as evidence."
        )
        audited_result = {
            **result,
            "success": False,
            "pipeline_code_verified": False,
            "pipeline_contract_gaps": gaps,
            "historical_contract_reaudit": True,
            "failed_stage": "generator",
            "failed_item_kind": "suite_pipeline",
            "failure_reason": audit_reason,
            "summary": audit_reason,
        }
        audited_refs = {
            **state.artifact_refs,
            "pipeline_contract_gaps": gaps,
            "historical_contract_reaudit": True,
        }
        return state.model_copy(update={"result": audited_result, "artifact_refs": audited_refs})

    @staticmethod
    def _authorize_job_owner(state: JobState, requesting_client_id: str) -> None:
        requesting_client_id = requesting_client_id.strip()
        if not requesting_client_id:
            return
        owner_client_id = str(state.artifact_refs.get("mcp_client_id") or "").strip()
        if owner_client_id != requesting_client_id:
            raise PermissionError("Authenticated MCP client cannot access this job.")

    def get_job_status(
        self,
        job_id: str,
        *,
        include_large_artifacts: bool = False,
        requesting_client_id: str = "",
    ) -> JobState:
        state = load_job_state(job_id)
        if not state:
            raise ValueError(f"Job not found: {job_id}")
        self._authorize_job_owner(state, requesting_client_id)
        state = self._audit_completed_suite_job_view(state)
        if (
            not include_large_artifacts
            and isinstance(state.result, dict)
            and _job_result_needs_compaction(state.result)
        ):
            state = state.model_copy(update={"result": _compact_job_result(state.result)})
        if not include_large_artifacts:
            state = _compact_target_http_failure_job_view(state)
        if requesting_client_id:
            state = _public_healing_job_view(state)
        elif isinstance(state.result, dict):
            # The local UI is allowed to retain the internal diagnostic
            # fields, but it should still show an actionable suggestion after
            # every failed Agent message.
            local_result = _append_public_failure_solutions(
                state.result,
                default_stage=state.current_stage or state.kind,
            )
            local_error = state.error
            if local_error:
                context = _failure_context_from_mapping(
                    state.result,
                    default_stage=state.current_stage or state.kind,
                    extra_failure=local_error,
                )
                local_error = _failure_message_with_solution(
                    local_error,
                    raw_failure=str(context.get("raw_failure") or ""),
                    failed_stage=str(context.get("failed_stage") or state.current_stage or state.kind),
                    failure_category=str(context.get("failure_category") or ""),
                    terminal_status=str(context.get("terminal_status") or ""),
                    triage_category=str(context.get("triage_category") or ""),
                    healer_skip_reason=str(context.get("healer_skip_reason") or ""),
                    semantic_contract_gaps=list(context.get("semantic_contract_gaps") or []),
                )
            state = state.model_copy(update={"result": local_result, "error": local_error})
        return state

    def get_context_budget_status(self, job_id: str, *, requesting_client_id: str = "") -> dict[str, Any]:
        job = self.get_job_status(job_id, requesting_client_id=requesting_client_id)
        context_budget = job.artifact_refs.get("context_budget") if isinstance(job.artifact_refs, dict) else {}
        if not isinstance(context_budget, dict):
            context_budget = {}
        return {
            "job_id": job_id,
            "status": job.status,
            "current_stage": job.current_stage,
            "context_budget": context_budget or _context_budget_status([]),
            "large_artifacts_compacted": bool(
                isinstance(job.result, dict) and job.result.get("large_artifacts_compacted")
            ),
            "artifact_refs": {
                "pipeline_action_dsl_path": job.artifact_refs.get("pipeline_action_dsl_path", ""),
                "pipeline_generated_code_path": job.artifact_refs.get("pipeline_generated_code_path", ""),
                "pipeline_failure_context_path": job.artifact_refs.get("pipeline_failure_context_path", ""),
                "final_generated_code_path": job.artifact_refs.get("final_generated_code_path", ""),
                "verified_playwright_code_paths": job.artifact_refs.get("verified_playwright_code_paths", []),
            },
        }

    def get_run_report(
        self,
        *,
        job_id: str = "",
        run_id: str = "",
        case_id: str = "",
        requesting_client_id: str = "",
    ) -> RunReport:
        if requesting_client_id and not job_id:
            raise PermissionError("Authenticated MCP clients must request reports by owned job_id.")
        if job_id:
            job = self.get_job_status(job_id, requesting_client_id=requesting_client_id)
            run_id = run_id or job.run_id
            case_id = case_id or job.case_id
            report_path = str(job.artifact_refs.get("report_path") or "")
            if report_path:
                return self._report_from_path(Path(report_path), job_id=job_id, run_id=run_id, case_id=case_id)
        if case_id:
            state = self.get_case_state(case_id)
            run_id = run_id or (state.run_ids[-1] if state.run_ids else "")
            if state.report_path:
                return self._report_from_path(Path(state.report_path), job_id=job_id, run_id=run_id, case_id=case_id)
        if run_id:
            run_dir = RUNS_DIR / run_id
            return self._report_from_path(run_dir / "report.md", job_id=job_id, run_id=run_id, case_id=case_id)
        raise ValueError("Provide job_id, run_id, or case_id.")

    def _report_from_path(self, path: Path, *, job_id: str = "", run_id: str = "", case_id: str = "") -> RunReport:
        report_markdown = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        run_dir = path.parent
        evidence = read_json(run_dir / "evidence.json")
        result = read_json(run_dir / "result.json")
        report_data: dict[str, Any] = {}
        raw_report = result.get("report")
        if isinstance(raw_report, dict):
            try:
                report_data = AgentRunReport.model_validate(raw_report).model_dump(
                    mode="json",
                    by_alias=True,
                    exclude_none=True,
                )
            except Exception:
                report_data = {}
        return RunReport(
            job_id=job_id,
            run_id=run_id or run_dir.name,
            case_id=case_id,
            schemaVersion=int(report_data.get("schemaVersion") or 1),
            report_markdown=report_markdown,
            report_path=str(path) if path.exists() else "",
            report=report_data,
            screenshots=[str(item) for item in result.get("screenshots", []) if str(item).strip()],
            trace_paths=[str(item) for item in result.get("trace_paths", []) if str(item).strip()],
            videos=[str(item) for item in result.get("videos", []) if str(item).strip()],
            evidence=evidence,
        )

    def match_route_assets(self, *, initial_url: str | None, instruction: str, limit: int = 5) -> dict[str, Any]:
        return {
            "enabled": False,
            "source": "platform_generation_context",
            "matches": [],
            "message": "Agent-side route asset recommendations were removed; use platform direct-parent context.",
        }

    def get_route_asset_library(self, *, initial_url: str | None = None, include_archived: bool = True) -> dict[str, Any]:
        return {
            "enabled": False,
            "source": "platform_generation_context",
            "assets": [],
            "message": "Agent-side route asset storage was removed.",
        }

    def save_route_asset(self, request: RouteAssetSaveRequest) -> dict[str, Any]:
        return {
            "enabled": False,
            "source": "platform_generation_context",
            "promoted": False,
            "message": "Agent-side route asset persistence was removed; save prerequisite nodes in the test platform.",
        }


_DEFAULT_SERVICE: AgentService | None = None


def get_default_service() -> AgentService:
    global _DEFAULT_SERVICE
    if _DEFAULT_SERVICE is None:
        _DEFAULT_SERVICE = AgentService(recover_persisted_jobs=True)
    return _DEFAULT_SERVICE
