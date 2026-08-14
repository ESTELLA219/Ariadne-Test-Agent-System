"""Schemas for the UI-independent Agent service layer.

These models are the boundary between local/debug UIs, future MCP tools, and
the staged Agent implementations. They intentionally keep external platform
IDs as opaque references owned by the caller.
"""

from __future__ import annotations

import hashlib
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .schemas import (
    HarnessTimelineEvent,
    ImmutableExpectationManifest,
    RepairEpisodeExport,
    UnknownFailurePolicy,
)


StageName = Literal[
    "architect",
    "planner",
    "generator",
    "runner",
    "healer",
    "route_assets",
    "report",
    "full_agent",
    "architect_review",
    "suite_runner",
    "api_document_parser",
    "api_planner",
    "karate_generator",
    "api_failure_analyzer",
    "api_auto",
]
JobStatusName = Literal["queued", "running", "waiting_approval", "completed", "failed"]


class ServiceEvent(BaseModel):
    at: str
    stage: str
    message: str
    level: Literal["info", "warning", "error"] = "info"


class CaseState(BaseModel):
    case_id: str
    platform_project_id: str = ""
    platform_suite_id: str = ""
    platform_scenario_id: str = ""
    platform_case_id: str = ""
    # Kept separate because platform_case_id is also accepted by legacy callers
    # as a local suite-item compatibility reference.
    platform_writeback_case_id: str = ""
    platform_writeback_enabled: bool = False
    suite_id: str = ""
    draft_id: str = ""
    route_id: str = ""
    # Deprecated migration field.  Agent no longer loads local route assets;
    # prerequisite nodes arrive through PlatformGenerationContext.
    route_asset_ids: list[str] = Field(default_factory=list)
    requirement: str = ""
    initial_url: str | None = None
    llm_provider: str = ""
    llm_model: str = ""
    current_stage: str = "created"
    plan_markdown: str = ""
    action_dsl: str = ""
    generated_code: str = ""
    generated_code_origin: str = ""
    healed_code: str = ""
    failure_context: str = ""
    immutable_expectations: list[dict[str, Any]] = Field(default_factory=list)
    immutable_manifest: ImmutableExpectationManifest | None = None
    repair_history: list[dict[str, Any]] = Field(default_factory=list)
    repair_episodes: list[RepairEpisodeExport] = Field(default_factory=list)
    harness_timeline: list[HarnessTimelineEvent] = Field(default_factory=list)
    terminal_status: str = ""
    public_outcome: dict[str, Any] = Field(default_factory=dict)
    verified_action_dsl: str = ""
    verified_generated_code: str = ""
    verified_runner_run_dir: str = ""
    healing_input_path: str = ""
    repair_history_path: str = ""
    verified_version_id: str = ""
    runner_result: dict[str, Any] | None = None
    healer_result: dict[str, Any] | None = None
    report_path: str = ""
    screenshots: list[str] = Field(default_factory=list)
    trace_paths: list[str] = Field(default_factory=list)
    videos: list[str] = Field(default_factory=list)
    run_ids: list[str] = Field(default_factory=list)
    events: list[ServiceEvent] = Field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""


class JobState(BaseModel):
    job_id: str
    kind: str
    status: JobStatusName = "queued"
    current_stage: str = ""
    progress: float = 0.0
    case_id: str = ""
    suite_id: str = ""
    run_id: str = ""
    error: str = ""
    result: dict[str, Any] | None = None
    artifact_refs: dict[str, Any] = Field(default_factory=dict)
    events: list[ServiceEvent] = Field(default_factory=list)
    harness_timeline: list[HarnessTimelineEvent] = Field(default_factory=list)
    created_at: str = ""
    started_at: str = ""
    updated_at: str = ""
    completed_at: str = ""


class JobStartResponse(BaseModel):
    job_id: str
    status: JobStatusName
    case_id: str = ""
    suite_id: str = ""
    message: str = ""


class ArchitectRequest(BaseModel):
    instruction: str
    initial_url: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    case_id: str = ""
    suite_id: str = ""
    suite_item_id: str = ""
    platform_project_id: str = ""
    platform_target_id: str = ""
    platform_environment_id: str = ""
    platform_account_id: str = ""
    platform_suite_id: str = ""
    platform_case_id: str = ""
    max_drafts: int | None = None
    max_permission_mode: bool | None = None
    # Platform-owned ephemeral runs never read Agent-persisted cases or route
    # assets.  Direct parent versions arrive through generation_context.
    isolated_context: bool = False
    browser_discovery_required: bool = False


class PlatformGenerationStep(BaseModel):
    """One immutable business step copied from a persisted platform case version."""

    id: str = ""
    action: str = ""
    expected_result: str = ""


class PlatformDirectParentCaseVersion(BaseModel):
    """A direct graph parent's exact saved version, pinned for one generation job."""

    model_config = ConfigDict(hide_input_in_errors=True)

    relation: Literal["direct_parent"] = "direct_parent"
    platform_case_id: str
    platform_case_version_id: str
    version_number: int = Field(ge=1)
    case_type: Literal["playwright-ui", "karate-api"] = "playwright-ui"
    case_code: str = ""
    name: str = ""
    description: str = ""
    precondition: str = ""
    steps: list[PlatformGenerationStep] = Field(default_factory=list)
    source_content: str = Field(repr=False)
    source_content_sha256: str = ""
    runtime_content_sha256: str = ""
    playwright_shared_asset_id: str = ""
    created_at: str = ""

    @field_validator("platform_case_id", "platform_case_version_id")
    @classmethod
    def require_pinned_parent_version_ids(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Pinned direct-parent versions require case ID and version ID.")
        return cleaned

    @field_validator("source_content")
    @classmethod
    def require_pinned_parent_source(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Pinned direct-parent versions require source content.")
        return value

    @model_validator(mode="after")
    def validate_source_content_sha256(self) -> "PlatformDirectParentCaseVersion":
        if self.source_content_sha256:
            actual = hashlib.sha256(self.source_content.encode("utf-8")).hexdigest()
            if actual != self.source_content_sha256.lower():
                raise ValueError("Pinned direct-parent source_content_sha256 does not match source_content.")
        return self


class PlatformGenerationContext(BaseModel):
    """Graph-bound, read-only evidence available only to Planner and Generator."""

    target_platform_case_id: str = ""
    target_case_in_graph: bool = False
    project_case_graph_updated_at: str = ""
    direct_parent_case_versions: list[PlatformDirectParentCaseVersion] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def validate_graph_binding(self) -> "PlatformGenerationContext":
        if self.direct_parent_case_versions and not self.target_case_in_graph:
            raise ValueError("Direct-parent versions require target_case_in_graph=true.")
        if self.target_case_in_graph and not self.target_platform_case_id.strip():
            raise ValueError("Graph-bound generation context requires target_platform_case_id.")
        parent_case_ids = [
            item.platform_case_id for item in self.direct_parent_case_versions
        ]
        if len(parent_case_ids) != len(set(parent_case_ids)):
            raise ValueError("Direct-parent generation context contains duplicate case IDs.")
        return self


class PlannerRequest(BaseModel):
    instruction: str
    initial_url: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    case_id: str = ""
    suite_id: str = ""
    suite_item_id: str = ""
    platform_project_id: str = ""
    platform_suite_id: str = ""
    platform_case_id: str = ""
    existing_plan: str = ""
    revision_feedback: str = ""
    browser_headless: bool | None = None
    explorer_enabled: bool = True
    prepared_case_context: str = ""
    setup_action_dsl: str = ""
    setup_reexplore_instruction: str = ""
    resolve_route_assets: bool = False
    allow_recovery_without_assets: bool = False
    allow_setup_failure_reexplore: bool = True
    allow_planner_recovery_fallback: bool = False
    max_permission_mode: bool | None = None
    allow_security_challenges: bool | None = None
    generation_context: PlatformGenerationContext = Field(
        default_factory=PlatformGenerationContext
    )


class SavePlanRequest(BaseModel):
    plan_markdown: str
    case_id: str = ""
    instruction: str = ""
    initial_url: str | None = None
    platform_project_id: str = ""
    platform_suite_id: str = ""
    platform_case_id: str = ""


class RecoveryDossier(BaseModel):
    """Latest evidence and progress history for one Generator recovery proposal.

    The model deliberately contains no site, page, menu, or case taxonomy.  The
    orchestration layer fills it from the latest Runner/static-gate evidence so
    Generator can change strategy without weakening the original requirement.
    All fields are optional for wire compatibility with pre-dossier callers.
    """

    attempt_number: int = Field(default=0, ge=0)
    latest_failure_summary: str = ""
    latest_failure_stage: str = ""
    latest_failure_type: str = ""
    latest_failure_category: str = ""
    latest_failure_fingerprint: str = ""
    failed_action_index: int | None = None
    failed_action: dict[str, Any] = Field(default_factory=dict)
    latest_evidence: list[str] = Field(default_factory=list)
    previous_candidate_code: str = ""
    previous_action_dsl: str = ""
    previous_candidate_fingerprint: str = ""
    previous_behavior_fingerprint: str = ""
    attempted_owners: list[str] = Field(default_factory=list)
    attempted_strategies: list[str] = Field(default_factory=list)
    proposal_rejections: list[str] = Field(default_factory=list)
    latest_progress_delta: list[str] = Field(default_factory=list)


class GeneratorRequest(BaseModel):
    instruction: str
    initial_url: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    case_id: str = ""
    suite_id: str = ""
    suite_item_id: str = ""
    platform_project_id: str = ""
    platform_suite_id: str = ""
    platform_case_id: str = ""
    platform_scenario_id: str = ""
    platform_writeback_case_id: str = ""
    platform_writeback_enabled: bool = False
    approved_plan: str = ""
    verify_with_runner: bool = False
    browser_headless: bool | None = None
    setup_action_dsl: str = ""
    setup_context: str = ""
    resolve_route_assets: bool = False
    recovery_dossier: RecoveryDossier | None = None
    generation_context: PlatformGenerationContext = Field(
        default_factory=PlatformGenerationContext
    )


class RouteAssetArtifactsRequest(BaseModel):
    instruction: str = ""
    initial_url: str | None = None
    case_id: str = ""
    suite_id: str = ""
    suite_item_id: str = ""
    platform_project_id: str = ""
    platform_suite_id: str = ""
    platform_case_id: str = ""
    route_asset_ids: list[str] = Field(default_factory=list)
    include_generated_code: bool = True
    persist_to_case_state: bool = True
    mark_used: bool = True
    match_limit: int = 1

    @field_validator("route_asset_ids", mode="before")
    @classmethod
    def split_route_asset_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.replace(",", "\n").splitlines() if item.strip()]
        return value


class RouteAssetArtifactsResponse(BaseModel):
    route_asset_ids: list[str] = Field(default_factory=list)
    assets: list[dict[str, Any]] = Field(default_factory=list)
    source: Literal["explicit_assets", "suite_item", "matched_assets", "case_state", "none"] = "none"
    prepared_context: str = ""
    plan_markdown: str = ""
    setup_action_dsl: str = ""
    generated_code: str = ""
    has_plan: bool = False
    has_action_dsl: bool = False
    has_generated_code: bool = False
    can_run_runner: bool = False
    next_step: str = ""
    warnings: list[str] = Field(default_factory=list)
    case_id: str = ""


class SaveGeneratedCodeRequest(BaseModel):
    generated_code: str
    case_id: str = ""
    instruction: str = ""
    initial_url: str | None = None
    action_dsl: str = ""
    platform_project_id: str = ""
    platform_suite_id: str = ""
    platform_case_id: str = ""
    platform_writeback_case_id: str = ""
    platform_writeback_enabled: bool = False


class RunnerRequest(BaseModel):
    instruction: str
    initial_url: str | None = None
    generated_code: str = ""
    generated_code_origin: str = ""
    case_id: str = ""
    platform_project_id: str = ""
    platform_suite_id: str = ""
    platform_case_id: str = ""
    browser_headless: bool | None = None
    plan_markdown: str = ""
    action_dsl: str = ""
    source_case_id: str = ""
    llm_provider: str = ""
    llm_model: str = ""
    save_passed_case: bool = False
    resolve_route_assets: bool = False
    immutable_manifest: ImmutableExpectationManifest | None = None
    unknown_failure_policy: UnknownFailurePolicy | None = None


class HealerRequest(BaseModel):
    instruction: str
    initial_url: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    case_id: str = ""
    platform_project_id: str = ""
    platform_suite_id: str = ""
    platform_case_id: str = ""
    approved_plan: str = ""
    action_dsl: str = ""
    generated_code: str = ""
    failure_context: str = ""
    healing_input: dict[str, Any] = Field(default_factory=dict)
    repair_history: list[dict[str, Any]] = Field(default_factory=list)
    immutable_manifest: ImmutableExpectationManifest | None = None
    allow_full_spec_regeneration: bool | None = None


class ApiDocumentParserRequest(BaseModel):
    document: dict[str, Any] | str
    operation_ids: list[str] = Field(default_factory=list)


class ApiPlannerRequest(BaseModel):
    document: dict[str, Any] | str
    instruction: str = ""
    operation_ids: list[str] = Field(default_factory=list)
    max_scenarios: int = Field(default=50, ge=1, le=200)


class KarateGeneratorRequest(BaseModel):
    plan: dict[str, Any]
    suite_name: str = "Karate API tests"


class ApiFailureAnalyzerRequest(BaseModel):
    success: bool = False
    stdout: str = ""
    stderr: str = ""
    error: str = ""
    runner: dict[str, Any] = Field(default_factory=dict)


class ApiAutoRequest(BaseModel):
    document: dict[str, Any] | str
    instruction: str = ""
    operation_ids: list[str] = Field(default_factory=list)
    max_scenarios: int = Field(default=50, ge=1, le=200)
    suite_name: str = "Karate API tests"
    case_id: str = ""


class SuiteRunRequest(BaseModel):
    suite_id: str
    initial_url: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    browser_headless: bool | None = None
    stop_on_failure: bool = True
    pipeline_mode: bool = True


class FullAgentRunRequest(BaseModel):
    instruction: str
    initial_url: str | None = None
    llm_provider: str | None = None
    llm_model: str | None = None
    case_id: str = ""
    platform_project_id: str = ""
    platform_suite_id: str = ""
    platform_case_id: str = ""
    platform_scenario_id: str = ""
    platform_writeback_case_id: str = ""
    platform_writeback_enabled: bool = False
    platform_auto_resolve: bool = False
    # Remote platform delivery.  Target credentials/headers are resolved from
    # Agent-side configuration; callers never send platform API secrets.
    platform_target_id: str = ""
    platform_base_url: str = ""
    platform_environment_id: str = ""
    platform_account_id: str = ""
    platform_writeback_required: bool = False
    platform_execute_after_writeback: bool = True
    platform_ephemeral: bool = False
    max_drafts: int | None = None
    browser_headless: bool | None = None
    planner_explorer_enabled: bool = True
    # Full Auto has one explicit local Runner per distinct candidate. Generator
    # only produces candidates; platform execution remains the final report gate.
    generator_live_verify: bool = False
    auto_heal: bool = True
    # Wire-compatible legacy fields. Full Auto recovery is now one evidence-led
    # candidate loop and never restarts the entire item.
    closed_loop_required: bool = False
    closed_loop_max_rounds: int = Field(default=3, ge=1, le=10)
    # Success-first recovery remains one loop, but may spend a generous bounded
    # amount of time producing and validating evidence-driven candidates.
    closed_loop_max_elapsed_seconds: int = Field(default=43200, ge=60, le=43200)
    closed_loop_max_repeated_failures: int = Field(default=2, ge=1, le=5)
    auto_recovery_max_cycles: int = Field(default=50, ge=1, le=50)
    recovery_max_proposals_per_failure: int = Field(default=20, ge=1, le=20)
    recovery_max_stagnant_failures: int = Field(default=50, ge=1, le=50)
    unknown_failure_policy: UnknownFailurePolicy | None = "single_diagnostic_heal"
    allow_full_spec_regeneration: bool | None = None
    # Retained as wire-compatible no-op fields; Agent-side route matching is removed.
    route_asset_match_limit: int = 0
    direct_reuse_min_score: float = 0.0
    max_auto_items: int = 30
    stop_on_failure: bool = True
    suite_pipeline_mode: bool = True
    require_architect_approval: bool = False
    validate_route_assets_before_reuse: bool = False
    # Full Auto must remain self-sufficient after live Planner failures. Callers
    # may explicitly disable the conservative fallback when they need strict
    # live-evidence-only behavior.
    allow_planner_recovery_fallback: bool = True
    max_permission_mode: bool | None = None
    allow_security_challenges: bool | None = None
    generation_context: PlatformGenerationContext = Field(
        default_factory=PlatformGenerationContext
    )


class PlatformBatchCase(BaseModel):
    platform_case_id: str
    instruction: str = ""
    case_id: str = ""
    generation_context: PlatformGenerationContext = Field(
        default_factory=PlatformGenerationContext
    )

    @field_validator("platform_case_id")
    @classmethod
    def require_platform_case_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("platform_case_id is required.")
        return cleaned


class PlatformBatchRunRequest(BaseModel):
    cases: list[PlatformBatchCase] = Field(min_length=1, max_length=30)
    platform_project_id: str = ""
    platform_target_id: str = ""
    platform_base_url: str = ""
    platform_environment_id: str = ""
    platform_account_id: str = ""
    llm_provider: str | None = None
    llm_model: str | None = None
    browser_headless: bool | None = None
    # Platform batch has one Local Runner per accepted candidate plus the final
    # platform report gate. This field remains wire-compatible; Full Auto keeps
    # Generator generation-only even when an older caller sends true.
    generator_live_verify: bool = False
    stop_on_failure: bool = True
    auto_heal: bool = True
    auto_recovery_max_cycles: int = Field(default=50, ge=1, le=50)
    recovery_max_proposals_per_failure: int = Field(default=20, ge=1, le=20)
    recovery_max_stagnant_failures: int = Field(default=50, ge=1, le=50)
    recovery_max_elapsed_seconds: int = Field(default=43200, ge=60, le=43200)
    unknown_failure_policy: UnknownFailurePolicy | None = "single_diagnostic_heal"
    allow_full_spec_regeneration: bool | None = None
    max_auto_items: int = Field(default=30, ge=1, le=30)
    suite_pipeline_mode: bool = True
    allow_planner_recovery_fallback: bool = True
    max_permission_mode: bool | None = None
    allow_security_challenges: bool | None = None


class SuiteItemPatchRequest(BaseModel):
    item_id: str = ""
    execution_order: int | None = None
    title: str | None = None
    instruction: str | None = None
    status: str | None = None
    depends_on_route: str | None = None
    depends_on_drafts: list[str] | None = None
    depends_on_assets: list[str] | None = None
    priority: str | None = None
    risk_level: str | None = None
    automatable: bool | None = None
    requires_human_confirmation: bool | None = None
    starts_from: str | None = None
    preconditions: list[str] | None = None
    success_criteria: list[str] | None = None
    data_requirements: list[str] | None = None
    tags: list[str] | None = None
    notes: str | None = None
    start: str | None = None
    end: str | None = None
    checkpoint_url_hint: str | None = None
    checkpoint_visible_texts: list[str] | None = None
    checkpoint_notes: str | None = None

    @field_validator(
        "depends_on_drafts",
        "depends_on_assets",
        "preconditions",
        "success_criteria",
        "data_requirements",
        "tags",
        "checkpoint_visible_texts",
        mode="before",
    )
    @classmethod
    def split_patch_string_lists(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.replace(",", "\n").splitlines() if item.strip()]
        return value


class SuiteUpdateRequest(BaseModel):
    suite_id: str
    routes: list[SuiteItemPatchRequest] = Field(default_factory=list)
    drafts: list[SuiteItemPatchRequest] = Field(default_factory=list)
    delete_route_ids: list[str] = Field(default_factory=list)
    delete_draft_ids: list[str] = Field(default_factory=list)
    approve_after_edit: bool = False
    max_permission_mode: bool | None = None

    @field_validator("delete_route_ids", "delete_draft_ids", mode="before")
    @classmethod
    def split_delete_ids(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.replace(",", "\n").splitlines() if item.strip()]
        return value


class SuiteApprovalRequest(BaseModel):
    suite_id: str
    approve_routes: bool = True
    approve_drafts: bool = True
    max_permission_mode: bool | None = None


class FullAgentContinueRequest(BaseModel):
    job_id: str
    suite_id: str = ""
    approve_suite: bool = True
    max_permission_mode: bool | None = None


class RunReport(BaseModel):
    job_id: str = ""
    run_id: str = ""
    case_id: str = ""
    schema_version: int = Field(default=1, alias="schemaVersion")
    report_markdown: str = ""
    report_path: str = ""
    report: dict[str, Any] = Field(default_factory=dict)
    screenshots: list[str] = Field(default_factory=list)
    trace_paths: list[str] = Field(default_factory=list)
    videos: list[str] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(populate_by_name=True)


class RouteAssetSaveRequest(BaseModel):
    suite_id: str = ""
    route_id: str = ""
    title: str = ""
    instruction: str = ""
    initial_url: str | None = None
    depends_on_assets: list[str] = Field(default_factory=list)
    start: str = ""
    end: str = ""
    checkpoint_url_hint: str = ""
    checkpoint_visible_texts: list[str] = Field(default_factory=list)
    checkpoint_notes: str = ""
    plan_markdown: str = ""
    action_dsl: str = ""
    generated_code: str = ""
    generated_code_origin: str = ""
    runner_run_dir: str = ""
    tags: list[str] = Field(default_factory=list)
    notes: str = ""

    @field_validator("checkpoint_visible_texts", "tags", mode="before")
    @classmethod
    def split_string_lists(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.replace(",", "\n").splitlines() if item.strip()]
        return value
