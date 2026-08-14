"""Shared schemas for the staged test-agent workflow."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator


class TestTask(BaseModel):
    instruction: str
    initial_url: str | None = None
    llm_provider: str
    llm_model: str


class TestCaseDraftStep(BaseModel):
    action: str
    expectedResult: str

    @field_validator("action", "expectedResult")
    @classmethod
    def validate_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Test case draft step action and expectedResult cannot be empty.")
        return cleaned


class TestCaseDraft(BaseModel):
    draft_id: str = ""
    execution_order: int = Field(default=0, ge=0)
    title: str
    instruction: str
    depends_on_route: str = ""
    depends_on_drafts: list[str] = Field(default_factory=list)
    depends_on_assets: list[str] = Field(default_factory=list)
    route_asset_match_notes: list[str] = Field(default_factory=list)
    starts_from: str = ""
    priority: Literal["P0", "P1", "P2"] = "P1"
    risk_level: Literal["readonly", "state_changing", "destructive", "blocked"] = "readonly"
    automatable: bool = True
    requires_human_confirmation: bool = True
    preconditions: list[str] = Field(default_factory=list)
    success_criteria: list[str] = Field(default_factory=list)
    steps: list[TestCaseDraftStep] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    related_verified_case_ids: list[str] = Field(default_factory=list)
    data_requirements: list[str] = Field(default_factory=list)
    notes: str = ""
    page_evidence: list[str] = Field(default_factory=list)
    status: Literal[
        "draft",
        "approved",
        "queued",
        "loaded",
        "planned",
        "generated",
        "route_covered",
        "runner_passed",
        "saved_verified",
        "verified",
        "failed",
        "rejected",
    ] = "draft"
    verified_case_id: str = ""
    covered_by_route: str = ""
    plan_markdown: str = ""
    action_dsl: str = ""
    generated_code: str = ""
    generated_code_origin: str = ""
    runner_run_dir: str = ""
    last_error: str = ""
    last_updated_at: str = ""

    @field_validator("title", "instruction")
    @classmethod
    def validate_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Test case draft title and instruction cannot be empty.")
        return cleaned

    @field_validator("success_criteria")
    @classmethod
    def validate_success_criteria(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value if item.strip()]
        if not cleaned:
            raise ValueError("Test case draft must include at least one success criterion.")
        return cleaned

    @model_validator(mode="after")
    def populate_legacy_step_fallback(self) -> "TestCaseDraft":
        if not self.steps:
            self.steps = [
                TestCaseDraftStep(
                    action=self.instruction,
                    expectedResult=(
                        "\n".join(self.success_criteria)
                        or "The described case goal is satisfied."
                    ),
                )
            ]
        return self

    @computed_field(return_type=str)
    @property
    def name(self) -> str:
        return self.title

    @computed_field(return_type=str)
    @property
    def description(self) -> str:
        return self.instruction

    @computed_field(return_type=str)
    @property
    def precondition(self) -> str:
        return "\n".join(self.preconditions)


class RouteCheckpoint(BaseModel):
    url_hint: str = ""
    visible_texts: list[str] = Field(default_factory=list)
    notes: str = ""


class RouteFragment(BaseModel):
    route_id: str = ""
    execution_order: int = Field(default=0, ge=0)
    scope: Literal["suite", "site", "global"] = "suite"
    title: str
    instruction: str
    depends_on_route: str = ""
    depends_on_assets: list[str] = Field(default_factory=list)
    route_asset_match_notes: list[str] = Field(default_factory=list)
    start: str = ""
    end: str = ""
    checkpoint: RouteCheckpoint = Field(default_factory=RouteCheckpoint)
    page_evidence: list[str] = Field(default_factory=list)
    status: Literal[
        "draft",
        "approved",
        "queued",
        "loaded",
        "planned",
        "generated",
        "runner_passed",
        "saved_verified",
        "verified",
        "failed",
        "rejected",
    ] = "draft"
    plan_markdown: str = ""
    action_dsl: str = ""
    generated_code: str = ""
    generated_code_origin: str = ""
    storage_state: str = ""
    runner_run_dir: str = ""
    last_error: str = ""
    last_updated_at: str = ""

    @field_validator("title", "instruction")
    @classmethod
    def validate_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Route fragment title and instruction cannot be empty.")
        return cleaned


class TestSuiteDraft(BaseModel):
    suite_id: str = ""
    source_requirement: str
    initial_url: str | None = None
    status: Literal["draft", "approved", "partially_approved", "archived"] = "draft"
    llm_provider: str = ""
    llm_model: str = ""
    created_at: str = ""
    updated_at: str = ""
    route_fragments: list[RouteFragment] = Field(default_factory=list)
    drafts: list[TestCaseDraft] = Field(default_factory=list)


class TestArchitectResult(BaseModel):
    success: bool
    summary: str = ""
    suite_id: str = ""
    suite: TestSuiteDraft | None = None
    raw_output: str = ""
    steps: list[str] = Field(default_factory=list)
    error: str | None = None


class TestPlanStep(BaseModel):
    id: str
    action: str
    expected_result: str = ""
    requires_browser: bool = True


class TestPlan(BaseModel):
    goal: str
    preconditions: list[str] = Field(default_factory=list)
    steps: list[TestPlanStep] = Field(default_factory=list)
    expected_result: str = ""
    risks: list[str] = Field(default_factory=list)


class PlannerRunResult(BaseModel):
    success: bool
    plan_markdown: str = ""
    steps: list[str] = Field(default_factory=list)
    error: str | None = None
    connected: bool = False
    tool_names: list[str] = Field(default_factory=list)
    planner_live_observed: bool = False
    planner_recovery_used: bool = False
    setup_reexplore_used: bool = False
    confidence: str = "normal"


class GeneratedTestResult(BaseModel):
    success: bool
    summary: str = ""
    code: str = ""
    action_dsl: str = ""
    raw_output: str = ""
    steps: list[str] = Field(default_factory=list)
    locator_decisions: list[str] = Field(default_factory=list)
    assertion_checks: list[str] = Field(default_factory=list)
    locator_risk_summary: dict[str, object] = Field(default_factory=dict)
    business_context_variables: list[str] = Field(default_factory=list)
    required_helpers: list[str] = Field(default_factory=list)
    error: str | None = None


class CaseAdaptResult(BaseModel):
    success: bool
    summary: str = ""
    plan_markdown: str = ""
    code: str = ""
    action_dsl: str = ""
    raw_output: str = ""
    changes: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    error: str | None = None


class HealingContractModel(BaseModel):
    """Camel-case compatible base for persisted P0-Final healing artifacts."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class BusinessExpectation(HealingContractModel):
    expectation_id: str = Field(alias="expectationId")
    source: Literal["requirement", "planner", "dsl"]
    text: str
    kind: str = "business"
    expected: Any = None
    protected_values: list[str] = Field(default_factory=list, alias="protectedValues")
    action_index: int | None = Field(default=None, alias="actionIndex")
    fingerprint: str = ""


class ExplicitTarget(HealingContractModel):
    target_type: str = Field(alias="targetType")
    value: str
    source: Literal["requirement", "planner", "dsl"]
    column: str = ""
    operator: str = "equals"
    action_index: int | None = Field(default=None, alias="actionIndex")


NormalizedFailureCategory = Literal[
    "TEST_IMPLEMENTATION_ERROR",
    "APPLICATION_BUG",
    "ENVIRONMENT_BLOCKED",
    "AUTH_OR_PERMISSION_BLOCKED",
    "TEST_DATA_REQUIRED",
    "UNKNOWN",
]

UnknownFailurePolicy = Literal["stop", "single_diagnostic_heal"]

HealingPatchScope = Literal[
    "NONE",
    "DSL_PATCH",
    "HELPER_ARGS_PATCH",
    "LOCAL_TS_PATCH",
    "FULL_SPEC_REGENERATION",
]


class ImmutableExpectationManifest(HealingContractModel):
    """Frozen business-intent contract shared by every recovery stage."""

    schema_version: int = Field(default=1, alias="schemaVersion")
    original_requirement_hash: str = Field(alias="originalRequirementHash")
    generation_context_hash: str = Field(default="", alias="generationContextHash")
    business_objects: list[str] = Field(default_factory=list, alias="businessObjects")
    explicit_targets: list[ExplicitTarget] = Field(default_factory=list, alias="explicitTargets")
    required_actions: list[str] = Field(default_factory=list, alias="requiredActions")
    required_assertions: list[BusinessExpectation] = Field(default_factory=list, alias="requiredAssertions")
    protected_values: list[str] = Field(default_factory=list, alias="protectedValues")
    forbidden_relaxations: list[str] = Field(default_factory=list, alias="forbiddenRelaxations")
    frozen_at: str = Field(default="", alias="frozenAt")


class RepairCapabilityCandidate(HealingContractModel):
    """Run-scoped, non-executable suggestion exported with a verified repair."""

    capability_id: str = Field(alias="capabilityId")
    status: Literal["candidate"] = "candidate"
    failure_type: str = Field(default="", alias="failureType")
    failure_stage: str = Field(default="", alias="failureStage")
    triage_category: str = Field(default="", alias="triageCategory")
    action_type: str = Field(default="", alias="actionType")
    patch_scope: HealingPatchScope = Field(default="NONE", alias="patchScope")
    repair_owner: str = Field(default="healer", alias="repairOwner")
    strategy_summary: str = Field(default="", alias="strategySummary")
    changed_fields: list[str] = Field(default_factory=list, alias="changedFields")
    helper_names: list[str] = Field(default_factory=list, alias="helperNames")
    compatibility: dict[str, Any] = Field(default_factory=dict)


class HarnessTimelineEvent(HealingContractModel):
    """Typed audit projection for Harness decisions; it is not a second state machine."""

    timestamp: str
    run_id: str = Field(default="", alias="runId")
    case_id: str = Field(default="", alias="caseId")
    stage: str
    event_type: str = Field(alias="eventType")
    attempt_number: int = Field(default=0, ge=0, alias="attemptNumber")
    failure_fingerprint: str = Field(default="", alias="failureFingerprint")
    triage_category: str = Field(default="", alias="triageCategory")
    normalized_category: NormalizedFailureCategory = Field(default="UNKNOWN", alias="normalizedCategory")
    recovery_owner: str = Field(default="", alias="recoveryOwner")
    decision: str = ""
    reason: str = ""
    patch_scope: HealingPatchScope = Field(default="NONE", alias="patchScope")
    before_code_hash: str = Field(default="", alias="beforeCodeHash")
    after_code_hash: str = Field(default="", alias="afterCodeHash")
    artifact_references: dict[str, Any] = Field(default_factory=dict, alias="artifactReferences")
    terminal_status: str = Field(default="", alias="terminalStatus")
    internal_only: bool = Field(default=True, alias="internalOnly")


class RepairEpisodeExport(HealingContractModel):
    """Versioned, redacted repair evidence emitted only after a verified PASS."""

    schema_version: int = Field(default=1, alias="schemaVersion")
    episode_id: str = Field(alias="episodeId")
    failure_fingerprint: str = Field(alias="failureFingerprint")
    failure_type: str = Field(default="", alias="failureType")
    triage_category: str = Field(default="", alias="triageCategory")
    normalized_category: NormalizedFailureCategory = Field(
        default="TEST_IMPLEMENTATION_ERROR",
        alias="normalizedCategory",
    )
    failure_stage: str = Field(default="", alias="failureStage")
    semantic_target_summary: dict[str, Any] = Field(default_factory=dict, alias="semanticTargetSummary")
    evidence_summary: list[str] = Field(default_factory=list, alias="evidenceSummary")
    repair_owner: str = Field(default="healer", alias="repairOwner")
    patch_scope: HealingPatchScope = Field(default="NONE", alias="patchScope")
    patch_summary: list[str] = Field(default_factory=list, alias="patchSummary")
    before_code_hash: str = Field(default="", alias="beforeCodeHash")
    after_code_hash: str = Field(default="", alias="afterCodeHash")
    verification_status: Literal["PASSED"] = Field(default="PASSED", alias="verificationStatus")
    immutable_intent_preserved: bool = Field(default=True, alias="immutableIntentPreserved")
    compatibility: dict[str, Any] = Field(default_factory=dict)
    provenance: dict[str, Any] = Field(default_factory=dict)
    capability_candidate: RepairCapabilityCandidate | None = Field(default=None, alias="capabilityCandidate")
    created_at: str = Field(default="", alias="createdAt")


class HealingRequirement(HealingContractModel):
    raw_text: str = Field(alias="rawText")
    immutable_expectations: list[BusinessExpectation] = Field(
        default_factory=list,
        alias="immutableExpectations",
    )
    explicit_targets: list[ExplicitTarget] = Field(default_factory=list, alias="explicitTargets")
    immutable_manifest: ImmutableExpectationManifest | None = Field(
        default=None,
        alias="immutableManifest",
    )


class HealingPlannerContext(HealingContractModel):
    markdown_plan: str = Field(alias="markdownPlan")
    failed_step_index: int = Field(default=-1, alias="failedStepIndex")
    failed_step: Any = Field(default=None, alias="failedStep")
    live_reexploration_plan: str = Field(default="", alias="liveReexplorationPlan")


class HealingGeneratedArtifacts(HealingContractModel):
    dsl: Any = None
    failed_dsl_action: Any = Field(default=None, alias="failedDslAction")
    playwright_code: str = Field(alias="playwrightCode")
    failed_code_snippet: str = Field(default="", alias="failedCodeSnippet")
    code_location: str = Field(default="", alias="codeLocation")


class HealingFailure(HealingContractModel):
    type: str
    stage: str
    message: str
    fingerprint: str
    candidates: list[dict[str, Any]] = Field(default_factory=list)


class HealingActivePage(HealingContractModel):
    url: str = ""
    title: str = ""
    page_index: int = Field(default=0, alias="pageIndex")
    page_count: int = Field(default=0, alias="pageCount")
    screenshot_path: str = Field(default="", alias="screenshotPath")
    snapshot_path: str = Field(default="", alias="snapshotPath")
    accessibility_snapshot: str = Field(default="", alias="accessibilitySnapshot")
    trace_path: str = Field(default="", alias="tracePath")


class NetworkEvidence(HealingContractModel):
    method: str = ""
    url: str = ""
    status: int | None = None
    resource_type: str = Field(default="", alias="resourceType")
    request_time: str = Field(default="", alias="requestTime")


class HealingRuntimeEvidence(HealingContractModel):
    network_requests: list[NetworkEvidence] = Field(default_factory=list, alias="networkRequests")
    console_messages: list[str] = Field(default_factory=list, alias="consoleMessages")
    page_warnings: list[str] = Field(default_factory=list, alias="pageWarnings")
    run_context: dict[str, Any] = Field(default_factory=dict, alias="runContext")


class HealingReexploration(HealingContractModel):
    source: str = "runner_active_page_evidence"
    performed: bool = False
    current_url: str = Field(default="", alias="currentUrl")
    snapshot_fingerprint: str = Field(default="", alias="snapshotFingerprint")
    regions: list[str] = Field(default_factory=list)
    table_headers: list[str] = Field(default_factory=list, alias="tableHeaders")
    column_map: dict[str, int] = Field(default_factory=dict, alias="columnMap")
    action_aliases: list[str] = Field(default_factory=list, alias="actionAliases")
    target_candidates: list[dict[str, Any]] = Field(default_factory=list, alias="targetCandidates")
    has_iframe: bool = Field(default=False, alias="hasIframe")
    has_multiple_pages: bool = Field(default=False, alias="hasMultiplePages")
    has_overlay: bool = Field(default=False, alias="hasOverlay")
    observations: list[str] = Field(default_factory=list)


class DslPatch(HealingContractModel):
    repair_type: Literal["dsl_patch"] = Field(default="dsl_patch", alias="repairType")
    failure_fingerprint: str = Field(alias="failureFingerprint")
    action_index: int = Field(alias="actionIndex")
    changes: dict[str, Any] = Field(default_factory=dict)
    reason: str
    expected_effect: str = Field(alias="expectedEffect")


class HelperArgsPatch(HealingContractModel):
    repair_type: Literal["helper_args_patch"] = Field(default="helper_args_patch", alias="repairType")
    failure_fingerprint: str = Field(default="", alias="failureFingerprint")
    action_index: int = Field(alias="actionIndex")
    helper_name: str = Field(alias="helperName")
    replace_args: dict[str, Any] = Field(default_factory=dict, alias="replaceArgs")
    reason: str
    expected_effect: str = Field(default="", alias="expectedEffect")


class TsPatch(HealingContractModel):
    repair_type: Literal["local_ts_patch"] = Field(default="local_ts_patch", alias="repairType")
    failure_fingerprint: str = Field(default="", alias="failureFingerprint")
    file: str
    start_line: int = Field(alias="startLine", ge=1)
    end_line: int = Field(alias="endLine", ge=1)
    replacement: str
    reason: str
    expected_effect: str = Field(default="", alias="expectedEffect")


HealingPatch = DslPatch | HelperArgsPatch | TsPatch


class RepairAttempt(HealingContractModel):
    attempt: int = Field(ge=1)
    failure_fingerprint: str = Field(alias="failureFingerprint")
    strategy: str
    patches: list[HealingPatch] = Field(default_factory=list)
    patch_fingerprint: str = Field(default="", alias="patchFingerprint")
    runner_success: bool | None = Field(default=None, alias="runnerSuccess")
    result_fingerprint: str = Field(default="", alias="resultFingerprint")
    runner_report_path: str = Field(default="", alias="runnerReportPath")
    active_page_url: str = Field(default="", alias="activePageUrl")
    target_reverified: bool = Field(default=False, alias="targetReverified")
    state_change_confirmed: bool = Field(default=False, alias="stateChangeConfirmed")
    refresh_confirmed: bool = Field(default=False, alias="refreshConfirmed")
    stop_reason: str = Field(default="", alias="stopReason")


class HealingInput(HealingContractModel):
    requirement: HealingRequirement
    planner_context: HealingPlannerContext = Field(alias="plannerContext")
    generated_artifacts: HealingGeneratedArtifacts = Field(alias="generatedArtifacts")
    failure: HealingFailure
    active_page: HealingActivePage = Field(alias="activePage")
    runtime_evidence: HealingRuntimeEvidence = Field(alias="runtimeEvidence")
    repair_history: list[RepairAttempt] = Field(default_factory=list, alias="repairHistory")
    reexploration: HealingReexploration = Field(default_factory=HealingReexploration)


HumanBlockedReason = Literal[
    "CREDENTIALS_INVALID",
    "ACCOUNT_LOCKED",
    "CAPTCHA_OR_MFA",
    "PASSWORD_CHANGE_REQUIRED",
    "FACE_VERIFICATION_REQUIRED",
    "PERMISSION_DENIED",
    "ENVIRONMENT_UNAVAILABLE",
    "MANUAL_APPROVAL_REQUIRED",
    "AUTOMATION_REVIEW_REQUIRED",
    "TEST_DATA_REQUIRED",
    "REQUIREMENT_AMBIGUOUS",
    "UNAUTHORIZED_IRREVERSIBLE_ACTION",
]


class HealingOutcome(HealingContractModel):
    status: Literal["PASSED", "SUT_DEFECT", "HUMAN_BLOCKED", "INTERNAL_AUTOMATION_FAILURE"]
    summary: str
    expected: list[str] = Field(default_factory=list)
    actual: str = ""
    business_object_id: str = Field(default="", alias="businessObjectId")
    action_time: str = Field(default="", alias="actionTime")
    evidence: list[str] = Field(default_factory=list)
    reason: HumanBlockedReason | None = None
    required_action: str = Field(default="", alias="requiredAction")
    resume_from_step: int | None = Field(default=None, alias="resumeFromStep")
    playwright_code: str = Field(default="", alias="playwrightCode")
    action_dsl: str = Field(default="", alias="actionDsl")
    report_path: str = Field(default="", alias="reportPath")
    repair_count: int = Field(default=0, alias="repairCount")
    maintenance_message: str = Field(default="", alias="maintenanceMessage")
    tester_visible: bool = Field(default=True, alias="testerVisible")
    internal_only: bool = Field(default=False, alias="internalOnly")
    repair_episode_id: str = Field(default="", alias="repairEpisodeId")


class RunnerFailureDiagnostic(BaseModel):
    failure_type: str = "UNKNOWN"
    failure_stage: str = "runner"
    message: str = ""
    semantic_target: dict[str, object] = Field(default_factory=dict)
    original_strategy: dict[str, object] = Field(default_factory=dict)
    candidate_count: int = 0
    logical_candidate_count: int = 0
    dom_clone_count: int = 0
    dom_candidate_count: int = 0
    visible_count: int = 0
    selected_candidate: dict[str, object] | None = None
    best_candidate: dict[str, object] | None = None
    candidates: list[dict[str, object]] = Field(default_factory=list)
    recommended_repair: str = ""
    current_url: str = ""
    page_title: str = ""
    code_location: str = ""
    source_line: str = ""
    screenshot_path: str = ""
    page_snapshot_path: str = ""
    run_context: dict[str, object] = Field(default_factory=dict)


AgentReportStatus = Literal["passed", "failed", "error", "skipped", "cancelled"]


class AgentReportConclusion(BaseModel):
    title: str = ""
    message: str = ""
    needs_attention: bool = Field(default=False, alias="needsAttention")

    model_config = ConfigDict(populate_by_name=True)


class AgentReportTiming(BaseModel):
    started_at: str = Field(default="", alias="startedAt")
    finished_at: str = Field(default="", alias="finishedAt")
    duration_ms: int | None = Field(default=None, alias="durationMs")

    model_config = ConfigDict(populate_by_name=True)


class AgentReportStep(BaseModel):
    index: int
    keyword: str = "操作"
    business_action: str = Field(default="", alias="businessAction")
    expected_result: str = Field(default="", alias="expectedResult")
    actual_result: str = Field(default="", alias="actualResult")
    status: AgentReportStatus = "skipped"
    duration_ms: int | None = Field(default=None, alias="durationMs")
    technical_detail: str | None = Field(default=None, alias="technicalDetail")

    model_config = ConfigDict(populate_by_name=True)


class AgentReportFailure(BaseModel):
    title: str = ""
    conclusion: str = ""
    expected_result: str = Field(default="", alias="expectedResult")
    actual_result: str = Field(default="", alias="actualResult")
    step_text: str | None = Field(default=None, alias="stepText")
    category: str = "原因待确认"
    technical_detail: str | None = Field(default=None, alias="technicalDetail")

    model_config = ConfigDict(populate_by_name=True)


class AgentReportEvidence(BaseModel):
    screenshots: list[str] = Field(default_factory=list)
    trace_paths: list[str] = Field(default_factory=list, alias="tracePaths")
    videos: list[str] = Field(default_factory=list)
    error_context_paths: list[str] = Field(default_factory=list, alias="errorContextPaths")
    page_snapshot_paths: list[str] = Field(default_factory=list, alias="pageSnapshotPaths")

    model_config = ConfigDict(populate_by_name=True)


class AgentRunReport(BaseModel):
    schema_version: int = Field(default=1, alias="schemaVersion")
    case_id: str = Field(default="", alias="caseId")
    initial_url: str = Field(default="", alias="initialUrl")
    status: AgentReportStatus = "error"
    conclusion: AgentReportConclusion = Field(default_factory=AgentReportConclusion)
    timing: AgentReportTiming = Field(default_factory=AgentReportTiming)
    steps: list[AgentReportStep] = Field(default_factory=list)
    failures: list[AgentReportFailure] = Field(default_factory=list)
    evidence: AgentReportEvidence = Field(default_factory=AgentReportEvidence)

    model_config = ConfigDict(populate_by_name=True)


class RunnerResult(BaseModel):
    success: bool
    summary: str = ""
    exit_code: int | None = None
    command: list[str] = Field(default_factory=list)
    spec_path: str = ""
    output_dir: str = ""
    stdout: str = ""
    stderr: str = ""
    trace_paths: list[str] = Field(default_factory=list)
    screenshots: list[str] = Field(default_factory=list)
    videos: list[str] = Field(default_factory=list)
    error_context_paths: list[str] = Field(default_factory=list)
    error_context_texts: list[str] = Field(default_factory=list)
    active_page_contexts: list[dict[str, object]] = Field(default_factory=list)
    page_snapshot_paths: list[str] = Field(default_factory=list)
    failure_diagnostics: list[RunnerFailureDiagnostic] = Field(default_factory=list)
    report_markdown: str = ""
    report_path: str = ""
    report: AgentRunReport | None = None
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int | None = None
    steps: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None


class FailureTriageResult(BaseModel):
    category: str = "unknown"
    normalized_category: NormalizedFailureCategory = "UNKNOWN"
    confidence: float = 0.0
    summary: str = ""
    recommended_action: str = "run_healer_once"
    recommended_owner: str = "healer"
    healer_allowed: bool = True
    should_rerun_planner: bool = False
    should_rerun_generator: bool = False
    requires_codebase_change: bool = False
    is_environment_blocker: bool = False
    reasons: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)


class HealerRunResult(BaseModel):
    success: bool
    summary: str = ""
    diagnosis: str = ""
    change_summary: str = ""
    healed_code: str = ""
    healed_action_dsl: str = ""
    repair_layer: str = ""
    patches: list[HealingPatch] = Field(default_factory=list)
    healing_input: dict[str, Any] = Field(default_factory=dict)
    reexploration: dict[str, Any] = Field(default_factory=dict)
    immutable_expectations_preserved: bool = True
    failure_fingerprint: str = ""
    patch_fingerprint: str = ""
    patch_scope: HealingPatchScope = "NONE"
    before_code_hash: str = ""
    after_code_hash: str = ""
    capability_candidate: dict[str, Any] = Field(default_factory=dict)
    raw_output: str = ""
    steps: list[str] = Field(default_factory=list)
    error: str | None = None


class ExecutionResult(BaseModel):
    success: bool
    summary: str
    steps: list[str] = Field(default_factory=list)
    error: str | None = None
    connected: bool = False
    tool_names: list[str] = Field(default_factory=list)


class FailureContext(BaseModel):
    summary: str
    error: str
    failed_steps: list[str] = Field(default_factory=list)
    last_steps: list[str] = Field(default_factory=list)


class HealAttempt(BaseModel):
    can_retry: bool = False
    reason: str = ""
    revised_instruction: str | None = None


class BugDraft(BaseModel):
    title: str
    reproduction_steps: list[str] = Field(default_factory=list)
    actual_result: str = ""
    expected_result: str = ""
    evidence: list[str] = Field(default_factory=list)
    severity: str = "normal"


class OrchestratorRunResult(BaseModel):
    success: bool
    summary: str
    steps: list[str] = Field(default_factory=list)
    error: str | None = None
    connected: bool = False
    tool_names: list[str] = Field(default_factory=list)
    plan: TestPlan | None = None
    failure_context: FailureContext | None = None
    heal_attempt: HealAttempt | None = None
    bug_draft: BugDraft | None = None
