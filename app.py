from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from difflib import unified_diff
from pathlib import Path
from typing import Any, Awaitable, TypeVar
import os

import streamlit as st
from dotenv import load_dotenv

from agent.cases import (
    CaseArtifact,
    SimilarCaseMatch,
    case_id_for,
    find_similar_cases,
    list_cases_for_url,
    load_case,
    load_case_by_id,
    normalize_instruction,
    normalize_url,
    save_case,
)
from agent.action_models import ActionPlan
from agent.action_schema import action_plan_to_json, normalize_runtime_action_plan, parse_action_plan_json
from agent.action_codegen import render_playwright_test
from agent.case_drafts import (
    APPROVED_OR_LATER_STATUSES,
    ROUTE_COVERED_STATUS,
    VERIFIED_STATUSES,
    assign_draft_ids,
    list_suite_drafts,
    load_suite_by_id,
    mark_passed_route_covered_drafts,
    mark_route_covered_drafts,
    save_suite_draft,
    suite_summary_rows,
    update_draft_status,
    update_route_fragment,
)
from agent.route_assets import (
    RouteNodeAsset,
    archive_route_asset,
    compose_asset_action_dsl,
    compose_asset_context_markdown,
    compose_asset_plan_markdown,
    expand_route_asset_chain,
    list_route_assets,
    mark_route_assets_used,
    match_route_assets,
    promote_passed_routes_from_suite,
    promote_route_fragment_to_asset,
    render_asset_generated_code,
    route_asset_id_for,
    route_asset_ids_for_draft,
    route_asset_ids_for_route,
    save_route_asset,
)
from agent.capabilities import record_capability_gap_event
from agent.api_document_parser import parse_api_document
from agent.api_models import ApiPlanResult
from agent.failure_triage import triage_runner_failure
from agent.graph import (
    base_url_for_provider,
    configured_llm_provider,
    default_model_for_provider,
    llm_provider_ids,
    llm_provider_label,
)
from agent.orchestrator import (
    run_architect_agent,
    run_generator_agent,
    run_healer_agent,
    run_planner_agent,
    run_runner_agent,
)
from agent.runner import (
    normalize_generated_code_for_runner,
    validate_generated_code_for_runner,
    validate_generated_code_syntax_for_runner,
)
from agent.run_artifacts import RUNS_DIR, save_run_artifact
from agent.safety import is_truthy, max_permission_mode_enabled, redact_sensitive_text, security_challenges_allowed
from agent.strategy_agents import (
    APIFailureAnalysisStrategy,
    APIPlanningStrategy,
    FailureAnalyzer,
    Generator,
    KarateGenerationStrategy,
    Planner,
)
import agent.service as agent_service_module
from agent.service_schemas import (
    CaseState,
    FullAgentContinueRequest,
    FullAgentRunRequest,
    SuiteItemPatchRequest,
    SuiteUpdateRequest,
)
from agent.schemas import (
    CaseAdaptResult,
    FailureTriageResult,
    GeneratedTestResult,
    HealerRunResult,
    PlannerRunResult,
    RunnerResult,
    RouteCheckpoint,
    RouteFragment,
    TestArchitectResult,
    TestCaseDraft,
    TestTask,
    TestSuiteDraft,
)


PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(PROJECT_ROOT / ".env")


def get_default_service() -> Any:
    """Return the current Agent service, reloading it after local service edits."""

    global agent_service_module
    service_path = Path(agent_service_module.__file__ or "")
    current_mtime = service_path.stat().st_mtime if service_path.exists() else 0.0
    loaded_mtime = float(getattr(agent_service_module, "SERVICE_SOURCE_MTIME", 0.0) or 0.0)
    if current_mtime > loaded_mtime + 0.001:
        agent_service_module = importlib.reload(agent_service_module)
    return agent_service_module.get_default_service()


def _format_agent_failure(
    message: Any,
    *,
    failed_stage: str = "",
    failure_category: str = "",
    triage_category: str = "",
    terminal_status: str = "",
) -> str:
    """Keep direct Agent UI errors actionable as well as service job errors."""

    return agent_service_module.format_agent_failure_message(
        message,
        failed_stage=failed_stage,
        failure_category=failure_category,
        triage_category=triage_category,
        terminal_status=terminal_status,
    )

DEFAULT_TARGET_URL = "https://example.com"
DEFAULT_TEST_GOAL = "登录系统（用户名密码登录），进入工作台首页；在搜索栏搜索目标业务入口并进入；在业务页面完成一次查询/新增操作后返回列表，确认操作结果正确显示。"
USER_PREFERENCES_PATH = PROJECT_ROOT / ".streamlit" / "workbench_preferences.json"
USER_PREFERENCES_VERSION = 2
MAX_FAILURE_STDIO_CHARS = 20000
MAX_FAILURE_CONTEXT_CHARS = 25000
MAX_ARTIFACT_INVENTORY_ITEMS = 80
MAX_AUTO_HEAL_HISTORY_ITEMS = 8

CASE_TABLE_COLUMN_LABELS = {
    "score": "匹配分数",
    "method": "复用方式",
    "status": "状态",
    "assets": "资产",
    "case_id": "用例 ID",
    "updated_at": "更新时间",
    "instruction": "完整需求",
}
SIMILAR_CASE_TABLE_DEFAULT_COLUMNS = ["updated_at", "instruction"]
SAME_URL_CASE_TABLE_DEFAULT_COLUMNS = ["updated_at", "instruction"]
TABLE_HEIGHT_MIN = 160
TABLE_HEIGHT_MAX = 720
TABLE_HEIGHT_DEFAULT = 260

REUSE_STRATEGY_LABELS = {
    "none": "由测试平台提供前置节点",
}
REUSE_STRATEGY_HELP = {
    "none": "Agent 不保存或推荐本地前置资产；仅消费测试平台传入的用例图上下文。",
}
WORKFLOW_STAGES = ("auto", "architect", "planner", "generator", "runner", "healer")
WORKFLOW_STAGE_LABELS = {
    "auto": "0. Auto",
    "architect": "1. Architect",
    "planner": "2. Planner",
    "generator": "3. Generator",
    "runner": "4. Runner",
    "healer": "5. Healer",
}
WORKFLOW_STAGE_DESCRIPTIONS = {
    "auto": "全自动编排：Planner、Generator、Runner、Healer 和总报告。",
    "architect": "拆分需求、管理草案和共享路径。",
    "planner": "探索页面并生成可编辑的测试计划。",
    "generator": "把计划渲染为 Action DSL 和 Playwright 代码。",
    "runner": "确定性运行 Playwright，PASS/FAIL 以这里为准。",
    "healer": "基于 Runner 证据修复生成代码。",
}

DRAFT_RISK_LABELS = {
    "readonly": "只读",
    "state_changing": "会改数据",
    "destructive": "高风险/破坏性",
    "blocked": "阻塞/需人工",
}
DRAFT_STATUS_LABELS = {
    "draft": "草案",
    "approved": "已批准",
    "queued": "已排队",
    "loaded": "已加载",
    "planned": "已生成计划",
    "generated": "已生成代码",
    "route_covered": "路径已覆盖",
    "runner_passed": "Runner 已通过",
    "saved_verified": "已保存验证",
    "verified": "已验证",
    "failed": "失败",
    "rejected": "已拒绝",
}

PERSISTED_STATE_KEYS = (
    "selected_provider",
    "planner_headless",
    "planner_explorer_enabled",
    "generator_headless",
    "generator_live_verify_enabled",
    "runner_headless",
    "healer_headless",
    "max_permission_mode",
    "allow_security_challenges",
    "architect_max_drafts",
    "require_approval",
    "auto_heal_enabled",
    "auto_heal_max_cycles",
    "auto_agent_max_items",
    "auto_agent_stop_on_failure",
    "auto_agent_suite_pipeline_mode",
    "auto_agent_require_architect_approval",
    "auto_agent_auto_refresh",
    "auto_agent_auto_heal",
    "platform_writeback_enabled",
    "platform_auto_resolve",
    "platform_scenario_id",
    "platform_writeback_case_id",
)

T = TypeVar("T")


def _run_async(coro: Awaitable[T]) -> T:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    if loop.is_running():
        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(lambda: asyncio.run(coro)).result()

    return loop.run_until_complete(coro)


def _load_user_preferences() -> dict[str, object]:
    if not USER_PREFERENCES_PATH.exists():
        return {}
    try:
        payload = json.loads(USER_PREFERENCES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    values = payload.get("values", payload)
    if not isinstance(values, dict):
        return {}
    migrated = dict(values)
    try:
        version = int(payload.get("version", 0))
    except (TypeError, ValueError):
        version = 0
    if version < 2:
        if migrated.get("auto_agent_require_architect_approval") is True:
            migrated["auto_agent_require_architect_approval"] = False
        if migrated.get("auto_agent_max_items") == 10:
            migrated["auto_agent_max_items"] = 30
    return migrated


def _preference_value(prefs: dict[str, object], key: str, default: object) -> object:
    if key not in prefs:
        return default
    value = prefs[key]
    if isinstance(default, bool):
        return value if isinstance(value, bool) else default
    if isinstance(default, int):
        if isinstance(value, int):
            return value
        return default
    if isinstance(default, list):
        if isinstance(value, list):
            return [str(item) for item in value]
        return default
    if isinstance(default, str):
        return str(value) if value is not None else default
    return value


def _clamp_table_height(value: object) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = TABLE_HEIGHT_DEFAULT
    return max(TABLE_HEIGHT_MIN, min(TABLE_HEIGHT_MAX, number))


def _default_architect_max_drafts() -> int:
    value = os.getenv("ARCHITECT_MAX_DRAFTS", "").strip()
    if not value.isdigit():
        return 12
    return max(3, min(30, int(value)))


def _clamp_architect_max_drafts(value: object) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = _default_architect_max_drafts()
    return max(3, min(30, number))


def _valid_table_columns(value: object, *, allowed: list[str], fallback: list[str]) -> list[str]:
    if not isinstance(value, list):
        return list(fallback)
    selected = [str(item) for item in value if str(item) in allowed]
    return selected or list(fallback)


def _valid_reuse_strategy(value: object) -> str:
    strategy = str(value or "none")
    return strategy if strategy in REUSE_STRATEGY_LABELS else "none"


def _valid_workflow_stage(value: object) -> str:
    stage = str(value or "auto")
    return stage if stage in WORKFLOW_STAGES else "auto"


def _set_reuse_strategy(value: object) -> None:
    strategy = _valid_reuse_strategy(value)
    st.session_state.reuse_strategy = strategy
    st.session_state.pending_reuse_strategy_widget = strategy


def _set_workflow_stage(value: object) -> None:
    _persist_current_editor_values()
    stage = _valid_workflow_stage(value)
    st.session_state.workflow_stage = stage
    st.session_state.pending_workflow_stage_widget = stage


def _sanitize_preference_state() -> None:
    st.session_state.similar_case_table_columns = _valid_table_columns(
        st.session_state.get("similar_case_table_columns"),
        allowed=["score", "method", "status", "case_id", "updated_at", "instruction"],
        fallback=SIMILAR_CASE_TABLE_DEFAULT_COLUMNS,
    )
    st.session_state.same_url_case_table_columns = _valid_table_columns(
        st.session_state.get("same_url_case_table_columns"),
        allowed=["status", "assets", "case_id", "updated_at", "instruction"],
        fallback=SAME_URL_CASE_TABLE_DEFAULT_COLUMNS,
    )
    st.session_state.similar_case_table_height = _clamp_table_height(
        st.session_state.get("similar_case_table_height")
    )
    st.session_state.same_url_case_table_height = _clamp_table_height(
        st.session_state.get("same_url_case_table_height")
    )
    st.session_state.architect_max_drafts = _clamp_architect_max_drafts(
        st.session_state.get("architect_max_drafts")
    )
    st.session_state.reuse_strategy = _valid_reuse_strategy(
        st.session_state.get("reuse_strategy")
    )
    provider_options = llm_provider_ids()
    if st.session_state.get("selected_provider") not in provider_options:
        try:
            st.session_state.selected_provider = configured_llm_provider()
        except ValueError:
            st.session_state.selected_provider = provider_options[0]


def _user_preference_snapshot() -> dict[str, object]:
    snapshot: dict[str, object] = {}
    for key in PERSISTED_STATE_KEYS:
        if key in st.session_state:
            value = st.session_state[key]
            if key.endswith("_table_height"):
                value = _clamp_table_height(value)
            elif key == "architect_max_drafts":
                value = _clamp_architect_max_drafts(value)
            elif key == "reuse_strategy":
                value = _valid_reuse_strategy(value)
            elif key.endswith("_table_columns"):
                allowed = (
                    ["score", "method", "status", "case_id", "updated_at", "instruction"]
                    if key == "similar_case_table_columns"
                    else ["status", "assets", "case_id", "updated_at", "instruction"]
                )
                fallback = (
                    SIMILAR_CASE_TABLE_DEFAULT_COLUMNS
                    if key == "similar_case_table_columns"
                    else SAME_URL_CASE_TABLE_DEFAULT_COLUMNS
                )
                value = _valid_table_columns(value, allowed=allowed, fallback=fallback)
            snapshot[key] = value

    for key, value in st.session_state.items():
        if str(key).startswith("model_"):
            snapshot[str(key)] = str(value)
    return snapshot


def _save_user_preferences() -> None:
    payload = {
        "version": USER_PREFERENCES_VERSION,
        "values": _user_preference_snapshot(),
    }
    try:
        USER_PREFERENCES_PATH.parent.mkdir(parents=True, exist_ok=True)
        USER_PREFERENCES_PATH.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        st.caption(f"无法保存工作区偏好设置：{exc}")


def _init_state() -> None:
    prefs = _load_user_preferences()
    try:
        default_provider = configured_llm_provider()
    except ValueError:
        default_provider = "openai"
    defaults = {
        "instruction_editor": DEFAULT_TEST_GOAL,
        "architect_suite_payload": {},
        "architect_suite_id": "",
        "architect_summary": "",
        "architect_raw_output": "",
        "architect_steps": [],
        "architect_error": "",
        "architect_notice": "",
        "architect_selected_draft_id": "",
        "pending_architect_selected_draft_id": "",
        "architect_selected_route_id": "",
        "pending_architect_selected_route_id": "",
        "show_quick_add_draft": False,
        "active_architect_suite_id": "",
        "active_architect_draft_id": "",
        "active_architect_draft_instruction": "",
        "active_architect_route_id": "",
        "active_architect_route_instruction": "",
        "active_architect_loaded_label": "",
        "selected_route_asset_ids": [],
        "route_asset_flow_editor": "",
        "route_asset_pending_flow_editor": None,
        "pending_reuse_strategy_widget": "",
        "workflow_stage": "auto",
        "pending_workflow_stage_widget": "",
        "auto_agent_job_id": "",
        "auto_agent_case_id": "",
        "auto_agent_status_payload": {},
        "auto_agent_result": {},
        "auto_agent_error": "",
        "auto_agent_route_asset_match_limit": 5,
        "auto_agent_direct_reuse_min_score": 0.68,
        "auto_agent_max_items": 30,
        "auto_agent_stop_on_failure": True,
        "auto_agent_require_architect_approval": False,
        "auto_agent_suite_pipeline_mode": True,
        "auto_agent_auto_refresh": True,
        "auto_agent_auto_heal": True,
        "platform_writeback_enabled": False,
        "platform_auto_resolve": True,
        "platform_scenario_id": "",
        "platform_writeback_case_id": "",
        "route_asset_notice": "",
        "auto_saved_case_id": "",
        "architect_max_drafts": _default_architect_max_drafts(),
        "plan_text": "",
        "_sync_plan_editor": False,
        "plan_approved": False,
        "planner_steps": [],
        "planner_error": "",
        "planner_tools": [],
        "planner_connected": False,
        "planner_recovery_used": False,
        "planner_confidence": "normal",
        "approved_plan_snapshot": "",
        "generated_code": "",
        "generated_code_origin": "",
        "manual_generated_code_override": "",
        "manual_generated_code_case_id": "",
        "manual_generated_code_instruction": "",
        "_sync_generated_code_editor": False,
        "generator_action_dsl": "",
        "generator_locator_decisions": [],
        "generator_assertion_checks": [],
        "generator_output": "",
        "generator_steps": [],
        "generator_error": "",
        "runner_success": None,
        "runner_success_case_id": "",
        "runner_success_code_snapshot": "",
        "runner_success_run_dir": "",
        "runner_summary": "",
        "runner_error": "",
        "runner_steps": [],
        "runner_exit_code": None,
        "runner_command": [],
        "runner_spec_path": "",
        "runner_output_dir": "",
        "runner_stdout": "",
        "runner_stderr": "",
        "runner_trace_paths": [],
        "runner_screenshots": [],
        "runner_videos": [],
        "runner_error_context_paths": [],
        "runner_error_context_texts": [],
        "runner_report_markdown": "",
        "runner_report_path": "",
        "failure_triage_category": "",
        "failure_triage_confidence": 0.0,
        "failure_triage_summary": "",
        "failure_triage_recommended_action": "",
        "failure_triage_recommended_owner": "",
        "failure_triage_healer_allowed": True,
        "failure_triage_should_rerun_planner": False,
        "failure_triage_should_rerun_generator": False,
        "failure_triage_requires_codebase_change": False,
        "failure_triage_is_environment_blocker": False,
        "failure_triage_reasons": [],
        "failure_triage_evidence": [],
        "failure_triage_steps": [],
        "healed_code": "",
        "_sync_healed_code_editor": False,
        "healer_summary": "",
        "healer_diagnosis": "",
        "healer_change_summary": "",
        "healer_output": "",
        "healer_steps": [],
        "healer_error": "",
        "failure_context": "",
        "_sync_failure_context_editor": False,
        "auto_heal_enabled": False,
        "auto_heal_max_cycles": 2,
        "auto_heal_steps": [],
        "auto_heal_history": [],
        "auto_recovery_steps": [],
        "planner_headless": is_truthy(os.getenv("HEADLESS")),
        "planner_explorer_enabled": not os.getenv("PLANNER_EXPLORER_ENABLED")
        or is_truthy(os.getenv("PLANNER_EXPLORER_ENABLED")),
        "generator_headless": True,
        "generator_live_verify_enabled": True,
        "runner_headless": not is_truthy(os.getenv("RUNNER_HEADED")),
        "healer_headless": not is_truthy(os.getenv("RUNNER_HEADED")),
        "max_permission_mode": (
            max_permission_mode_enabled()
            if os.getenv("AGENT_MAX_PERMISSION") is not None
            else True
        ),
        "allow_security_challenges": (
            security_challenges_allowed()
            if os.getenv("AGENT_ALLOW_SECURITY_CHALLENGES") is not None
            else True
        ),
        "code_promotion_notice": "",
        "require_approval": True,
        "current_case_id": "",
        "case_loaded_id": "",
        "case_notice": "",
        "active_case_instruction": "",
        "pending_instruction_editor_value": "",
        "reuse_summary": "",
        "reuse_diff": "",
        "smart_reuse_adapter_enabled": False,
        "reuse_strategy": "none",
        "selected_provider": default_provider,
        "similar_case_table_columns": SIMILAR_CASE_TABLE_DEFAULT_COLUMNS,
        "similar_case_table_height": TABLE_HEIGHT_DEFAULT,
        "similar_case_overview_expanded": False,
        "same_url_case_table_columns": SAME_URL_CASE_TABLE_DEFAULT_COLUMNS,
        "same_url_case_table_height": TABLE_HEIGHT_DEFAULT,
        "same_url_case_overview_expanded": False,
        "last_runner_run_dir": "",
        "last_healer_run_dir": "",
    }
    for key, value in defaults.items():
        st.session_state.setdefault(key, _preference_value(prefs, key, value))
    for key, value in prefs.items():
        if str(key).startswith("model_"):
            st.session_state.setdefault(str(key), str(value))
    if int(st.session_state.get("_applied_preferences_version", 0) or 0) < USER_PREFERENCES_VERSION:
        st.session_state.auto_agent_require_architect_approval = bool(
            _preference_value(prefs, "auto_agent_require_architect_approval", False)
        )
        st.session_state.auto_agent_max_items = int(
            _preference_value(prefs, "auto_agent_max_items", 30)
        )
        st.session_state._applied_preferences_version = USER_PREFERENCES_VERSION
    _sanitize_preference_state()


def _copy_editor_to_state(state_key: str, editor_key: str) -> None:
    if editor_key in st.session_state:
        sync_flag_by_editor = {
            "plan_text_editor": "_sync_plan_editor",
            "generated_code_editor": "_sync_generated_code_editor",
            "healed_code_editor": "_sync_healed_code_editor",
            "failure_context_editor": "_sync_failure_context_editor",
        }
        value = st.session_state[editor_key]
        marker_key = f"_{editor_key}_last_synced_value"
        last_synced_value = st.session_state.get(marker_key)
        editor_dirty = last_synced_value is not None and value != last_synced_value
        flag_key = sync_flag_by_editor.get(editor_key, "")
        if flag_key and st.session_state.get(flag_key):
            state_value = st.session_state.get(state_key, "")
            if editor_dirty and str(value).strip():
                st.session_state[state_key] = value
                st.session_state[marker_key] = value
                st.session_state[flag_key] = False
                if editor_key == "generated_code_editor":
                    _remember_manual_generated_code(value)
                return
            if str(state_value).strip() or not str(value).strip():
                st.session_state[editor_key] = state_value
                st.session_state[marker_key] = state_value
                st.session_state[flag_key] = False
                return
            st.session_state[flag_key] = False
        if not editor_dirty:
            return
        st.session_state[state_key] = value
        st.session_state[marker_key] = value
        if editor_key == "generated_code_editor":
            _remember_manual_generated_code(value)


def _sync_editor_from_state(state_key: str, editor_key: str, flag_key: str) -> None:
    state_value = st.session_state[state_key]
    editor_exists = editor_key in st.session_state
    editor_value = st.session_state.get(editor_key, "")
    marker_key = f"_{editor_key}_last_synced_value"
    last_synced_value = st.session_state.get(marker_key)
    editor_dirty = editor_exists and last_synced_value is not None and editor_value != last_synced_value

    if editor_dirty and str(editor_value).strip():
        st.session_state[state_key] = editor_value
        st.session_state[flag_key] = False
        st.session_state[marker_key] = editor_value
        return

    if not editor_exists or st.session_state.get(flag_key):
        st.session_state[editor_key] = state_value
        st.session_state[marker_key] = state_value
        st.session_state[flag_key] = False
    elif marker_key not in st.session_state:
        st.session_state[marker_key] = editor_value


def _sync_editors_from_state() -> None:
    _sync_editor_from_state("plan_text", "plan_text_editor", "_sync_plan_editor")
    _sync_editor_from_state("generated_code", "generated_code_editor", "_sync_generated_code_editor")
    _sync_editor_from_state("healed_code", "healed_code_editor", "_sync_healed_code_editor")
    _sync_editor_from_state("failure_context", "failure_context_editor", "_sync_failure_context_editor")


def _update_plan_text_from_editor() -> None:
    plan_text = _plan_text_input_value()
    st.session_state.plan_text = plan_text
    if (
        st.session_state.get("plan_approved")
        and _normalized_artifact_text(st.session_state.get("approved_plan_snapshot", ""))
        != _normalized_artifact_text(plan_text)
    ):
        st.session_state.plan_approved = False
        st.session_state.approved_plan_snapshot = ""
    if "plan_text_editor" in st.session_state:
        st.session_state["_plan_text_editor_last_synced_value"] = st.session_state.plan_text_editor


def _update_generated_code_from_editor() -> None:
    _copy_editor_to_state("generated_code", "generated_code_editor")


def _remember_manual_generated_code(
    code: str,
    *,
    case_id: str = "",
    instruction: str = "",
) -> None:
    if not str(code).strip():
        _clear_manual_generated_code_override()
        return
    st.session_state.manual_generated_code_override = str(code)
    st.session_state.generated_code_origin = "manual"
    if case_id:
        st.session_state.manual_generated_code_case_id = case_id
    if instruction:
        st.session_state.manual_generated_code_instruction = instruction


def _clear_manual_generated_code_override() -> None:
    st.session_state.manual_generated_code_override = ""
    st.session_state.manual_generated_code_case_id = ""
    st.session_state.manual_generated_code_instruction = ""


def _manual_generated_code_override_value(*, case_id: str = "", instruction: str = "") -> str:
    code = str(st.session_state.get("manual_generated_code_override", "")).strip()
    if not code:
        return ""
    override_case_id = str(st.session_state.get("manual_generated_code_case_id", "") or "")
    override_instruction = str(st.session_state.get("manual_generated_code_instruction", "") or "")
    if override_case_id and case_id and override_case_id != case_id:
        return ""
    if override_instruction and instruction and override_instruction != instruction:
        return ""
    return str(st.session_state.get("manual_generated_code_override", ""))


def _persist_current_editor_values() -> None:
    active_stage = _valid_workflow_stage(st.session_state.get("workflow_stage"))
    if active_stage == "planner":
        _update_plan_text_from_editor()
        st.session_state._sync_plan_editor = False
    elif active_stage == "generator":
        _update_generated_code_from_editor()
        st.session_state._sync_generated_code_editor = False
    elif active_stage == "healer":
        _update_healed_code_from_editor()
        _update_failure_context_from_editor()
        st.session_state._sync_healed_code_editor = False
        st.session_state._sync_failure_context_editor = False


def _persist_workflow_stage_widget_change() -> None:
    _persist_current_editor_values()
    st.session_state.workflow_stage = _valid_workflow_stage(
        st.session_state.get("workflow_stage_widget")
    )


def _generated_code_input_value() -> str:
    editor_value = str(st.session_state.get("generated_code_editor", ""))
    state_value = str(st.session_state.get("generated_code", ""))
    return editor_value if editor_value.strip() else state_value


def _plan_text_input_value() -> str:
    editor_value = str(st.session_state.get("plan_text_editor", ""))
    state_value = str(st.session_state.get("plan_text", ""))
    approved_snapshot = str(st.session_state.get("approved_plan_snapshot", ""))
    if editor_value.strip():
        return editor_value
    if state_value.strip():
        return state_value
    if approved_snapshot.strip():
        return approved_snapshot
    return editor_value if "plan_text_editor" in st.session_state else state_value


def _normalized_artifact_text(value: object) -> str:
    """Normalize editor-only whitespace without changing the saved artifact."""

    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def _render_generated_code_from_action_dsl(*, instruction: str, initial_url: str) -> str:
    action_dsl = str(st.session_state.get("generator_action_dsl", "")).strip()
    if not action_dsl:
        return ""
    plan = normalize_runtime_action_plan(parse_action_plan_json(action_dsl))
    return render_playwright_test(
        TestTask(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider="",
            llm_model="",
        ),
        plan,
    )


def _normalize_generated_code_state_for_runner(*, instruction: str, initial_url: str) -> str:
    current_code = st.session_state.generated_code.strip()
    action_dsl = str(st.session_state.get("generator_action_dsl", "")).strip()
    origin = str(st.session_state.get("generated_code_origin", "")).strip().lower()
    if action_dsl and origin not in {"manual", "healer"}:
        try:
            canonical_code = _render_generated_code_from_action_dsl(
                instruction=instruction,
                initial_url=initial_url,
            )
        except (TypeError, ValueError):
            canonical_code = ""
        if canonical_code.strip() and canonical_code.strip() != current_code:
            current_code = canonical_code.strip()
            st.session_state.generated_code = current_code
            st.session_state.generated_code_origin = "action_dsl"
            st.session_state._sync_generated_code_editor = True
            st.session_state.code_promotion_notice = "Runner rebuilt the stale generated code from the validated Action DSL before execution."
    normalized = normalize_generated_code_for_runner(current_code)
    if normalized != st.session_state.generated_code.strip():
        st.session_state.generated_code = normalized
        st.session_state._sync_generated_code_editor = True
        st.session_state.code_promotion_notice = (
            "运行 Runner 前已规范化生成代码：验证码环境变量将从 process.env 读取。"
        )
    return normalized


def _clear_runner_pass_snapshot() -> None:
    st.session_state.runner_success_case_id = ""
    st.session_state.runner_success_code_snapshot = ""
    st.session_state.runner_success_run_dir = ""
    _clear_failure_triage()


def _clear_current_runner_result() -> None:
    st.session_state.runner_success = None
    st.session_state.runner_summary = ""
    st.session_state.runner_error = ""
    st.session_state.runner_steps = []
    st.session_state.runner_exit_code = None
    st.session_state.runner_command = []
    st.session_state.runner_spec_path = ""
    st.session_state.runner_output_dir = ""
    st.session_state.runner_stdout = ""
    st.session_state.runner_stderr = ""
    st.session_state.runner_trace_paths = []
    st.session_state.runner_screenshots = []
    st.session_state.runner_videos = []
    st.session_state.runner_error_context_paths = []
    st.session_state.runner_error_context_texts = []
    st.session_state.runner_report_markdown = ""
    st.session_state.runner_report_path = ""
    st.session_state.last_runner_run_dir = ""
    st.session_state.failure_context = ""
    st.session_state._sync_failure_context_editor = True
    _clear_runner_pass_snapshot()


def _clear_failure_triage() -> None:
    st.session_state.failure_triage_category = ""
    st.session_state.failure_triage_confidence = 0.0
    st.session_state.failure_triage_summary = ""
    st.session_state.failure_triage_recommended_action = ""
    st.session_state.failure_triage_recommended_owner = ""
    st.session_state.failure_triage_healer_allowed = True
    st.session_state.failure_triage_should_rerun_planner = False
    st.session_state.failure_triage_should_rerun_generator = False
    st.session_state.failure_triage_requires_codebase_change = False
    st.session_state.failure_triage_is_environment_blocker = False
    st.session_state.failure_triage_reasons = []
    st.session_state.failure_triage_evidence = []
    st.session_state.failure_triage_steps = []


def _store_failure_triage(triage: FailureTriageResult) -> None:
    st.session_state.failure_triage_category = triage.category
    st.session_state.failure_triage_confidence = triage.confidence
    st.session_state.failure_triage_summary = triage.summary
    st.session_state.failure_triage_recommended_action = triage.recommended_action
    st.session_state.failure_triage_recommended_owner = triage.recommended_owner
    st.session_state.failure_triage_healer_allowed = triage.healer_allowed
    st.session_state.failure_triage_should_rerun_planner = triage.should_rerun_planner
    st.session_state.failure_triage_should_rerun_generator = triage.should_rerun_generator
    st.session_state.failure_triage_requires_codebase_change = triage.requires_codebase_change
    st.session_state.failure_triage_is_environment_blocker = triage.is_environment_blocker
    st.session_state.failure_triage_reasons = triage.reasons
    st.session_state.failure_triage_evidence = triage.evidence
    st.session_state.failure_triage_steps = triage.steps


def _case_save_block_reason(*, initial_url: str, instruction: str, code: str) -> str | None:
    if not code.strip():
        return "只有 Runner PASS 后才能保存，但当前还没有可运行的生成代码。"

    if not st.session_state.runner_success:
        return "只有 Runner PASS 后才能保存当前用例。"

    expected_case_id = case_id_for(initial_url, instruction)
    if st.session_state.get("runner_success_case_id") != expected_case_id:
        return "最近一次 Runner PASS 属于其他 URL 或测试目标。请先为当前用例运行 Runner。"

    if st.session_state.get("runner_success_code_snapshot", "").strip() != code.strip():
        return "生成代码在最近一次 Runner PASS 后发生过变化。请重新运行 Runner 并通过后再保存。"

    return None


def _update_healed_code_from_editor() -> None:
    _copy_editor_to_state("healed_code", "healed_code_editor")


def _promote_healed_code_to_generated() -> bool:
    _update_healed_code_from_editor()
    healed_code = st.session_state.healed_code.strip()
    if not healed_code:
        st.session_state.code_promotion_notice = ""
        return False

    validation_error = _apply_healed_code_to_generated(healed_code)
    if validation_error:
        st.session_state.healer_error = f"Healer 输出未应用：{validation_error}"
        st.session_state.code_promotion_notice = ""
        return False

    st.session_state.healer_error = ""
    st.session_state.code_promotion_notice = "Healer 输出已作为当前 Generator 代码。"
    return True


def _apply_healed_code_to_generated(healed_code: str) -> str | None:
    validation_error = validate_generated_code_for_runner(healed_code, check_runtime_env=False)
    if validation_error:
        return validation_error

    syntax_error = validate_generated_code_syntax_for_runner(healed_code)
    if syntax_error:
        return syntax_error

    _clear_manual_generated_code_override()
    st.session_state.generated_code = healed_code
    st.session_state.generated_code_origin = "healer"
    st.session_state._sync_generated_code_editor = True
    st.session_state.generator_error = ""
    _clear_current_runner_result()
    return None


def _update_failure_context_from_editor() -> None:
    _copy_editor_to_state("failure_context", "failure_context_editor")


def _set_editor_value(state_key: str, editor_key: str, value: str) -> None:
    if state_key == "generated_code":
        _clear_manual_generated_code_override()
    if state_key == "plan_text":
        st.session_state.planner_recovery_used = False
        st.session_state.planner_confidence = "normal"
    st.session_state[state_key] = value
    if state_key == "generated_code":
        st.session_state.generated_code_origin = "restored"
    st.session_state[editor_key] = value
    st.session_state[f"_{editor_key}_last_synced_value"] = value


def _clear_case_assets_from_state() -> None:
    _set_editor_value("plan_text", "plan_text_editor", "")
    _set_editor_value("generated_code", "generated_code_editor", "")
    _set_editor_value("healed_code", "healed_code_editor", "")
    _clear_current_runner_result()
    st.session_state.plan_approved = False
    st.session_state.approved_plan_snapshot = ""
    st.session_state.planner_recovery_used = False
    st.session_state.planner_confidence = "normal"
    st.session_state.generator_output = ""
    st.session_state.generator_error = ""
    st.session_state.generator_steps = []
    st.session_state.generator_action_dsl = ""
    st.session_state.generated_code_origin = ""
    st.session_state.generator_locator_decisions = []
    st.session_state.generator_assertion_checks = []
    st.session_state.healer_summary = ""
    st.session_state.healer_diagnosis = ""
    st.session_state.healer_change_summary = ""
    st.session_state.healer_output = ""
    st.session_state.healer_error = ""
    st.session_state.healer_steps = []
    st.session_state.auto_heal_steps = []
    st.session_state.auto_heal_history = []
    st.session_state.auto_recovery_steps = []
    st.session_state.code_promotion_notice = ""


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _runner_run_metadata(run_dir: str | Path) -> dict[str, Any]:
    path = Path(str(run_dir))
    metadata = _read_json_file(path / "metadata.json")
    result = _read_json_file(path / "result.json")
    return {
        "run_dir": str(path),
        "metadata": metadata,
        "result": result,
        "report_path": str(path / "report.md"),
    }


def _load_runner_run_dir_into_state(
    run_dir: str,
    *,
    case_id: str = "",
    code_snapshot: str = "",
) -> bool:
    if not run_dir:
        return False
    run_path = Path(run_dir)
    metadata = _read_json_file(run_path / "metadata.json")
    result = _read_json_file(run_path / "result.json")
    if not metadata and not result:
        return False

    report_path = run_path / "report.md"
    report_markdown = ""
    if report_path.is_file():
        report_markdown = report_path.read_text(encoding="utf-8", errors="replace")
    else:
        report_markdown = str(result.get("report_markdown") or "")

    screenshots = result.get("screenshots")
    if not isinstance(screenshots, list):
        screenshots = []
    if not screenshots:
        screenshots = sorted(
            str(path)
            for path in (run_path / "screenshots").glob("*")
            if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
        )

    trace_paths = result.get("trace_paths") if isinstance(result.get("trace_paths"), list) else []
    videos = result.get("videos") if isinstance(result.get("videos"), list) else []
    error_context_paths = (
        result.get("error_context_paths")
        if isinstance(result.get("error_context_paths"), list)
        else []
    )
    error_context_texts = (
        result.get("error_context_texts")
        if isinstance(result.get("error_context_texts"), list)
        else []
    )
    command = result.get("command") if isinstance(result.get("command"), list) else []
    steps = result.get("steps") if isinstance(result.get("steps"), list) else []

    success_value = result.get("success", metadata.get("success"))
    st.session_state.runner_success = bool(success_value) if success_value is not None else None
    st.session_state.runner_summary = str(result.get("summary") or "")
    st.session_state.runner_error = str(result.get("error") or "")
    st.session_state.runner_steps = [str(step) for step in steps]
    st.session_state.runner_exit_code = result.get("exit_code")
    st.session_state.runner_command = [str(item) for item in command]
    st.session_state.runner_spec_path = str(result.get("spec_path") or "")
    st.session_state.runner_output_dir = str(result.get("output_dir") or "")
    st.session_state.runner_stdout = str(result.get("stdout") or "")
    st.session_state.runner_stderr = str(result.get("stderr") or "")
    st.session_state.runner_trace_paths = [str(item) for item in trace_paths]
    st.session_state.runner_screenshots = [str(item) for item in screenshots]
    st.session_state.runner_videos = [str(item) for item in videos]
    st.session_state.runner_error_context_paths = [str(item) for item in error_context_paths]
    st.session_state.runner_error_context_texts = [str(item) for item in error_context_texts]
    st.session_state.runner_report_markdown = report_markdown
    st.session_state.runner_report_path = str(report_path) if report_path.is_file() else str(result.get("report_path") or "")
    st.session_state.last_runner_run_dir = str(run_path)
    if st.session_state.runner_success:
        st.session_state.runner_success_case_id = case_id or str(metadata.get("case_id") or "")
        st.session_state.runner_success_code_snapshot = code_snapshot.strip()
        st.session_state.runner_success_run_dir = str(run_path)
    return True


def _case_runner_metadata() -> dict[str, object]:
    run_dir = st.session_state.get("runner_success_run_dir") or st.session_state.get("last_runner_run_dir", "")
    metadata: dict[str, object] = {}
    if run_dir:
        metadata.update(
            {
                "runner_run_dir": run_dir,
                "runner_report_path": str(Path(str(run_dir)) / "report.md"),
                "runner_success": st.session_state.runner_success,
                "runner_exit_code": st.session_state.runner_exit_code,
                "runner_summary": redact_sensitive_text(st.session_state.runner_summary),
                "runner_updated_at": datetime.now().isoformat(timespec="seconds"),
            }
        )
    return metadata


def _apply_case_artifact(artifact: CaseArtifact) -> None:
    saved_instruction = str(
        artifact.metadata.get("instruction") or artifact.metadata.get("instruction_preview") or ""
    ).strip()
    if saved_instruction:
        st.session_state.active_case_instruction = saved_instruction
        st.session_state.pending_instruction_editor_value = saved_instruction
    if artifact.has_plan:
        _set_editor_value("plan_text", "plan_text_editor", artifact.plan_markdown)
        st.session_state.plan_approved = True
        st.session_state.approved_plan_snapshot = artifact.plan_markdown
    if artifact.has_code:
        _set_editor_value(
            "generated_code",
            "generated_code_editor",
            normalize_generated_code_for_runner(artifact.generated_code),
        )
        st.session_state.generator_error = ""
        st.session_state.generator_action_dsl = ""
        st.session_state.generator_locator_decisions = []
        st.session_state.generator_assertion_checks = []
        st.session_state.code_promotion_notice = ""

    loaded = []
    if artifact.has_plan:
        loaded.append("plan")
    if artifact.has_code:
        loaded.append("Playwright code")
    if loaded:
        st.session_state.case_notice = f"已加载保存的用例资产：{', '.join(loaded)}。"
        st.session_state.case_loaded_id = artifact.case_id
        st.session_state.active_case_instruction = saved_instruction or st.session_state.active_case_instruction
    runner_run_dir = str(artifact.metadata.get("runner_run_dir") or "")
    if runner_run_dir and _load_runner_run_dir_into_state(
        runner_run_dir,
        case_id=artifact.case_id,
        code_snapshot=normalize_generated_code_for_runner(artifact.generated_code),
    ):
        st.session_state.case_notice = (
            (st.session_state.case_notice + " " if st.session_state.case_notice else "")
            + f"已加载最近 Runner 报告：{runner_run_dir}。"
        )


def _case_option_label(artifact: CaseArtifact) -> str:
    preview = str(artifact.metadata.get("instruction_preview") or artifact.case_id)
    updated_at = str(artifact.metadata.get("updated_at") or "未知时间")
    status = str(artifact.metadata.get("status") or "未知")
    assets = []
    if artifact.has_plan:
        assets.append("plan")
    if artifact.has_code:
        assets.append("code")
    suffix = "/".join(assets) if assets else "仅元数据"
    return f"{updated_at} | {status} | {suffix} | {artifact.case_id} | {preview[:48]}"


def _case_instruction_text(artifact: CaseArtifact) -> str:
    return str(
        artifact.metadata.get("instruction")
        or artifact.metadata.get("instruction_preview")
        or ""
    ).strip()


def _case_assets_label(artifact: CaseArtifact) -> str:
    assets = []
    if artifact.has_plan:
        assets.append("plan.md")
    if artifact.has_code:
        assets.append("test.spec.ts")
    return ", ".join(assets) if assets else "仅元数据"


def _render_case_details(
    artifact: CaseArtifact,
    *,
    title: str,
    key_prefix: str,
    expanded: bool = True,
    extra_rows: list[tuple[str, str]] | None = None,
) -> None:
    instruction = _case_instruction_text(artifact)
    metadata = artifact.metadata
    with st.expander(title, expanded=expanded):
        cols = st.columns([1, 1, 1])
        cols[0].caption(f"用例 ID：{artifact.case_id}")
        cols[1].caption(f"状态：{metadata.get('status', '未知')}")
        cols[2].caption(f"更新时间：{metadata.get('updated_at', '未知时间')}")
        st.caption(f"资产：{_case_assets_label(artifact)}")
        target_url = str(metadata.get("target_url") or "")
        if target_url:
            st.caption(f"目标 URL：{target_url}")
        if extra_rows:
            for label, value in extra_rows:
                if value:
                    st.caption(f"{label}：{value}")
        st.text_area(
            "完整历史需求",
            value=instruction or "（元数据中没有保存需求）",
            height=150,
            disabled=True,
            label_visibility="collapsed",
            key=f"{key_prefix}_{artifact.case_id}_instruction",
        )
        st.caption(f"存储位置：{artifact.case_dir}")


def _case_table_column_config() -> dict[str, object]:
    return {
        key: st.column_config.TextColumn(label)
        for key, label in CASE_TABLE_COLUMN_LABELS.items()
    }


def _render_case_table_preferences(
    *,
    table_name: str,
    column_key: str,
    height_key: str,
    expanded_key: str,
    allowed_columns: list[str],
    fallback_columns: list[str],
) -> tuple[list[str], int]:
    st.session_state[column_key] = _valid_table_columns(
        st.session_state.get(column_key),
        allowed=allowed_columns,
        fallback=fallback_columns,
    )
    st.session_state[height_key] = _clamp_table_height(st.session_state.get(height_key))

    controls = st.columns([3, 1, 1])
    with controls[0]:
        selected_columns = st.multiselect(
            f"{table_name}显示列",
            options=allowed_columns,
            format_func=lambda key: CASE_TABLE_COLUMN_LABELS.get(key, key),
            key=column_key,
        )
    with controls[1]:
        table_height = st.slider(
            f"{table_name}高度",
            min_value=TABLE_HEIGHT_MIN,
            max_value=TABLE_HEIGHT_MAX,
            step=20,
            key=height_key,
        )
    with controls[2]:
        st.checkbox(
            "默认展开",
            key=expanded_key,
            help="保存为下次打开工作区时这个概览是否默认展开。",
        )

    if not selected_columns:
        st.warning("至少选择一列；本次临时显示完整需求。")
        selected_columns = ["instruction"]
    return selected_columns, int(table_height)


def _short_unified_diff(before: str, after: str, *, fromfile: str, tofile: str, max_lines: int = 120) -> str:
    lines = list(
        unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=fromfile,
            tofile=tofile,
            lineterm="",
            n=3,
        )
    )
    if len(lines) > max_lines:
        lines = [*lines[:max_lines], f"... diff truncated, {len(lines) - max_lines} more lines"]
    return "\n".join(lines)


def _combined_reuse_diff(
    *,
    source_plan: str,
    adapted_plan: str,
    source_code: str,
    adapted_code: str,
) -> str:
    sections: list[str] = []
    plan_diff = _short_unified_diff(
        source_plan,
        adapted_plan,
        fromfile="source plan.md",
        tofile="adapted plan.md",
    )
    code_diff = _short_unified_diff(
        source_code,
        adapted_code,
        fromfile="source test.spec.ts",
        tofile="adapted test.spec.ts",
    )
    if plan_diff:
        sections.extend(["# Plan diff", plan_diff])
    if code_diff:
        sections.extend(["# Code diff", code_diff])
    return "\n\n".join(sections).strip()


def _render_reuse_summary() -> None:
    if not st.session_state.reuse_summary:
        return
    st.success(st.session_state.reuse_summary)
    if st.session_state.reuse_diff:
        with st.expander("查看复用差异", expanded=True):
            st.code(st.session_state.reuse_diff, language="diff")


def _should_use_smart_reuse_adapter(match: SimilarCaseMatch) -> bool:
    if not st.session_state.smart_reuse_adapter_enabled:
        return False
    return match.needs_model_adapter


def _apply_adapted_similar_case(
    *,
    match_case_id: str,
    source_plan: str,
    source_code: str,
    adapted_plan: str,
    adapted_code: str,
    changes: list[str],
    initial_url: str,
    instruction: str,
    provider: str,
    model: str,
    action_dsl: str = "",
    raw_output: str = "",
    adapter_steps: list[str] | None = None,
    reuse_method: str = "本地快速复用",
) -> bool:
    validation_error = validate_generated_code_for_runner(adapted_code, check_runtime_env=False)
    if validation_error:
        st.session_state.generator_error = (
            "复用结果未应用：迁移后的代码不是完整可执行的 Playwright Test 文件。"
            f"\n\n{validation_error}"
        )
        st.session_state.code_promotion_notice = ""
        st.session_state.generator_steps = [
            f"复用相似案例 {match_case_id} 的 plan/code。",
            f"复用方式：{reuse_method}。",
            "复用结果未通过 Runner 执行前校验，因此没有覆盖当前 generated code。",
        ]
        st.session_state.reuse_summary = "复用结果未应用：迁移后的代码未通过 Runner 执行前校验。"
        st.session_state.reuse_diff = _combined_reuse_diff(
            source_plan=source_plan,
            adapted_plan=adapted_plan,
            source_code=source_code,
            adapted_code=adapted_code,
        )
        return False

    _set_editor_value("plan_text", "plan_text_editor", adapted_plan)
    _set_editor_value("generated_code", "generated_code_editor", adapted_code)
    st.session_state.plan_approved = bool(adapted_plan.strip())
    st.session_state.approved_plan_snapshot = adapted_plan if adapted_plan.strip() else ""
    st.session_state.generator_error = ""
    st.session_state.generator_action_dsl = action_dsl
    st.session_state.generator_locator_decisions = []
    st.session_state.generator_assertion_checks = []
    st.session_state.generator_output = raw_output
    st.session_state.code_promotion_notice = "当前代码来自相似案例复用；已按当前需求迁移改动，可直接运行 Runner 验证。"
    st.session_state.generator_steps = [
        f"复用相似案例 {match_case_id} 的 plan/code。",
        f"复用方式：{reuse_method}。",
        *(f"迁移改动：{change}" for change in changes),
        "未重新调用 Planner 或 Generator；Runner 仍是最终 PASS/FAIL 来源。",
    ]
    if adapter_steps:
        st.session_state.generator_steps.extend(adapter_steps)
    st.session_state.active_case_instruction = instruction
    _set_reuse_strategy("case")
    st.session_state.selected_route_asset_ids = []
    st.session_state.route_asset_notice = "已应用完整历史用例复用，当前全局节点流程已取消应用。"
    change_text = "；".join(changes) if changes else "无迁移改动"
    st.session_state.reuse_summary = (
        f"已复用相似案例 {match_case_id}。复用方式：{reuse_method}。迁移改动：{change_text}。现在可以直接运行 Runner。"
    )
    st.session_state.reuse_diff = _combined_reuse_diff(
        source_plan=source_plan,
        adapted_plan=adapted_plan,
        source_code=source_code,
        adapted_code=adapted_code,
    )
    st.session_state.case_notice = (
        f"已复用相似案例 {match_case_id}。复用方式：{reuse_method}。"
        f"迁移改动：{change_text}。请先成功运行 Runner，再保存该用例。"
    )
    return True


def _sync_case_from_inputs(initial_url: str, instruction: str, *, preserve_current_assets: bool = False) -> CaseArtifact:
    artifact = load_case(initial_url, instruction)
    if st.session_state.current_case_id != artifact.case_id:
        st.session_state.current_case_id = artifact.case_id
        st.session_state.case_loaded_id = ""
        st.session_state.active_case_instruction = instruction
        _clear_manual_generated_code_override()
        if preserve_current_assets:
            st.session_state.case_notice = st.session_state.get("case_notice", "")
            return artifact
        st.session_state.selected_route_asset_ids = []
        st.session_state.route_asset_flow_editor = ""
        if _reuse_strategy() == "route_assets":
            _set_reuse_strategy("auto")
        st.session_state.case_notice = ""
        st.session_state.reuse_summary = ""
        st.session_state.reuse_diff = ""
        _clear_current_runner_result()
        if artifact.exists:
            _apply_case_artifact(artifact)
        else:
            _clear_case_assets_from_state()
            st.session_state.case_notice = "当前 URL 和测试目标还没有保存过的资产。"
    return load_case(initial_url, instruction)


def _save_current_case(
    *,
    initial_url: str,
    instruction: str,
    provider: str,
    model: str,
    status: str = "runner_passed",
    plan_override: str | None = None,
    code_override: str | None = None,
) -> CaseArtifact | None:
    st.session_state.case_notice = "当前用例由测试平台保存；Agent 不再写入本地 case 资产。"
    return None

    # Legacy local-cache implementation below is intentionally unreachable.
    if plan_override is None:
        _update_plan_text_from_editor()
    if code_override is None:
        _update_generated_code_from_editor()

    plan = (plan_override if plan_override is not None else st.session_state.plan_text).strip()
    code = (code_override if code_override is not None else st.session_state.generated_code).strip()
    if not plan and not code:
        st.session_state.case_notice = "Nothing to save yet. Generate or paste a plan/code first."
        return None

    save_block_reason = _case_save_block_reason(
        initial_url=initial_url,
        instruction=instruction,
        code=code,
    )
    if save_block_reason:
        st.session_state.case_notice = save_block_reason
        return None

    artifact = save_case(
        initial_url=initial_url,
        instruction=instruction,
        plan_markdown=plan if plan else None,
        generated_code=code if code else None,
        llm_provider=provider,
        llm_model=model,
        status=status,
        extra_metadata=_case_runner_metadata(),
    )
    st.session_state.current_case_id = artifact.case_id
    st.session_state.case_loaded_id = artifact.case_id
    st.session_state.active_case_instruction = instruction
    st.session_state.case_notice = f"已保存用例资产到 {artifact.case_dir}。"
    _mark_active_architect_draft_status(
        "saved_verified",
        instruction=instruction,
        verified_case_id=artifact.case_id,
        runner_run_dir=st.session_state.get("runner_success_run_dir", ""),
    )
    return artifact


def _auto_save_runner_passed_case(
    *,
    initial_url: str,
    instruction: str,
    provider: str,
    model: str,
    tested_code: str,
    runner_run_dir: str,
) -> CaseArtifact | None:
    st.session_state.case_notice = "Runner 结果由测试平台保存；Agent 不再自动沉淀本地 case。"
    return None

    # Legacy local-cache implementation below is intentionally unreachable.
    plan = st.session_state.plan_text.strip()
    code = tested_code.strip()
    if not code:
        return None

    suite_id = st.session_state.get("active_architect_suite_id", "")
    draft_id = st.session_state.get("active_architect_draft_id", "")
    extra_metadata = _case_runner_metadata()
    extra_metadata.update(
        {
            "runner_run_dir": runner_run_dir,
            "runner_report_path": str(Path(runner_run_dir) / "report.md"),
            "runner_success": True,
            "runner_summary": redact_sensitive_text(st.session_state.runner_summary),
            "runner_updated_at": datetime.now().isoformat(timespec="seconds"),
        }
    )
    if _active_draft_matches_instruction(instruction):
        extra_metadata.update(
            {
                "source_suite_id": suite_id,
                "source_draft_id": draft_id,
                "auto_saved_after_runner_pass": True,
            }
        )

    artifact = save_case(
        initial_url=initial_url,
        instruction=instruction,
        plan_markdown=plan if plan else None,
        generated_code=code,
        llm_provider=provider,
        llm_model=model,
        status="runner_passed",
        extra_metadata=extra_metadata,
    )
    st.session_state.current_case_id = artifact.case_id
    st.session_state.case_loaded_id = artifact.case_id
    st.session_state.active_case_instruction = instruction
    st.session_state.auto_saved_case_id = artifact.case_id
    st.session_state.case_notice = f"Runner PASS。已自动保存验证通过的用例到 {artifact.case_dir}。"

    _mark_active_architect_draft_status(
        "saved_verified",
        instruction=instruction,
        verified_case_id=artifact.case_id,
        runner_run_dir=runner_run_dir,
    )
    return artifact


def _render_case_cache(
    *,
    artifact: CaseArtifact,
    initial_url: str,
    instruction: str,
    provider: str,
    model: str,
) -> None:
    st.info("用例保存与前置节点复用由测试平台管理；Agent 仅使用本次运行状态和平台传入的前置节点图。")
    return

    # Legacy local-cache/recommendation UI below is intentionally unreachable.
    with st.expander("用例缓存", expanded=artifact.exists or bool(st.session_state.case_notice)):
        st.caption(f"用例 ID：{artifact.case_id}")
        st.caption(f"存储位置：{artifact.case_dir}")

        if artifact.exists:
            parts = []
            if artifact.has_plan:
                parts.append("plan.md")
            if artifact.has_code:
                parts.append("test.spec.ts")
            st.success(f"已找到保存资产：{', '.join(parts) if parts else '仅元数据'}")
        else:
            st.info("当前 URL 和测试目标还没有保存过的资产。")
        st.caption("Runner PASS 后会自动保存当前验证通过的用例；“保存当前用例”仅用于重新保存或恢复。")

        if st.session_state.case_notice:
            st.caption(st.session_state.case_notice)
        _render_reuse_summary()

        case_reuse_disabled_reason = _case_reuse_disabled_reason()
        if case_reuse_disabled_reason:
            st.info(case_reuse_disabled_reason)

        similar_matches = find_similar_cases(initial_url, instruction, limit=5) if not case_reuse_disabled_reason else []
        if similar_matches:
            st.markdown("#### 相似案例复用")
            st.caption(
                "当新需求和历史案例共享登录、导航或主体流程时，可以复用历史 plan/code；系统会先做本地快速补丁，必要时用智能复用适配器对小改动做局部适配。"
            )
            with st.expander("推荐候选概览", expanded=st.session_state.similar_case_overview_expanded):
                selected_columns, table_height = _render_case_table_preferences(
                    table_name="推荐候选",
                    column_key="similar_case_table_columns",
                    height_key="similar_case_table_height",
                    expanded_key="similar_case_overview_expanded",
                    allowed_columns=["score", "method", "status", "case_id", "updated_at", "instruction"],
                    fallback_columns=SIMILAR_CASE_TABLE_DEFAULT_COLUMNS,
                )
                st.dataframe(
                    [
                        {
                            "score": f"{match.score:.0%}",
                            "method": "Smart" if match.needs_model_adapter else "Fast",
                            "status": str(match.artifact.metadata.get("status") or "未知"),
                            "case_id": match.artifact.case_id,
                            "updated_at": str(match.artifact.metadata.get("updated_at") or "未知时间"),
                            "instruction": _case_instruction_text(match.artifact),
                        }
                        for match in similar_matches
                    ],
                    hide_index=True,
                    column_order=selected_columns,
                    column_config=_case_table_column_config(),
                    height=table_height,
                    width="stretch",
                )
            match_options = [match.artifact.case_id for match in similar_matches]
            selected_match_case_id = st.selectbox(
                "推荐复用的历史案例",
                options=match_options,
                format_func=lambda case_id: next(
                    (
                        f"{match.score:.0%} | {'Smart' if match.needs_model_adapter else 'Fast'} | "
                        f"{match.artifact.metadata.get('status', '未知')} | "
                        f"{match.artifact.metadata.get('updated_at', '未知时间')} | "
                        f"{match.artifact.case_id} | "
                        f"{match.artifact.metadata.get('instruction_preview', match.artifact.case_id)[:48]}"
                        for match in similar_matches
                        if match.artifact.case_id == case_id
                    ),
                    case_id,
                ),
                key=f"similar_case_select_{artifact.case_id}",
            )
            selected_match = next(
                match for match in similar_matches if match.artifact.case_id == selected_match_case_id
            )
            use_smart_adapter = _should_use_smart_reuse_adapter(selected_match)
            reuse_method = "智能局部适配" if use_smart_adapter else "本地快速补丁"
            st.info(f"{selected_match.reason} 来源案例：{selected_match.artifact.case_id}")
            if selected_match.changes:
                st.caption("迁移改动：" + "；".join(selected_match.changes))
            st.caption(f"本次应用方式：{reuse_method}")
            _render_case_details(
                selected_match.artifact,
                title="当前选中的推荐案例详情",
                key_prefix=f"similar_case_detail_{artifact.case_id}",
                expanded=True,
                extra_rows=[
                    ("匹配分数", f"{selected_match.score:.0%}"),
                    ("复用方式", reuse_method),
                    ("迁移改动", "；".join(selected_match.changes)),
                    ("复用原因", selected_match.reason),
                ],
            )
            apply_disabled = selected_match.needs_model_adapter and not st.session_state.smart_reuse_adapter_enabled
            if apply_disabled:
                st.warning("这个候选存在本地规则未覆盖的小变化。打开左侧智能复用适配器后再应用，避免原样复制旧 plan/code。")
            if st.button("应用复用结果", key=f"apply_similar_{artifact.case_id}", disabled=apply_disabled):
                if use_smart_adapter:
                    with st.spinner("智能复用适配器正在局部改写历史 plan/code..."):
                        adapter_result = _run_case_adapter(
                            instruction=instruction,
                            initial_url=initial_url,
                            provider=provider,
                            model=model,
                            source_instruction=str(selected_match.artifact.metadata.get("instruction") or ""),
                            source_plan_markdown=selected_match.artifact.plan_markdown,
                            source_generated_code=selected_match.artifact.generated_code,
                        )
                    if not adapter_result.success:
                        st.session_state.generator_error = adapter_result.error or "智能复用适配失败。"
                        st.session_state.generator_output = adapter_result.raw_output
                        st.session_state.generator_steps = adapter_result.steps
                        st.error(_format_agent_failure(st.session_state.generator_error, failed_stage="Generator"))
                    else:
                        applied = _apply_adapted_similar_case(
                            match_case_id=selected_match.artifact.case_id,
                            source_plan=selected_match.artifact.plan_markdown,
                            source_code=selected_match.artifact.generated_code,
                            adapted_plan=adapter_result.plan_markdown,
                            adapted_code=adapter_result.code,
                            changes=adapter_result.changes,
                            initial_url=initial_url,
                            instruction=instruction,
                            provider=provider,
                            model=model,
                            action_dsl=adapter_result.action_dsl,
                            raw_output=adapter_result.raw_output,
                            adapter_steps=adapter_result.steps,
                            reuse_method=reuse_method,
                        )
                        if applied:
                            st.rerun()
                        else:
                            st.error(_format_agent_failure(st.session_state.generator_error, failed_stage="Generator"))
                else:
                    applied = _apply_adapted_similar_case(
                        match_case_id=selected_match.artifact.case_id,
                        source_plan=selected_match.artifact.plan_markdown,
                        source_code=selected_match.artifact.generated_code,
                        adapted_plan=selected_match.adapted_plan_markdown,
                        adapted_code=selected_match.adapted_generated_code,
                        changes=selected_match.changes,
                        initial_url=initial_url,
                        instruction=instruction,
                        provider=provider,
                        model=model,
                        reuse_method=reuse_method,
                    )
                    if applied:
                        st.rerun()
                    else:
                        st.error(_format_agent_failure(st.session_state.generator_error, failed_stage="Generator"))

        same_url_cases = [
            candidate
            for candidate in list_cases_for_url(initial_url)
            if candidate.case_id != artifact.case_id
        ] if not case_reuse_disabled_reason else []
        if same_url_cases:
            options = [candidate.case_id for candidate in same_url_cases]
            with st.expander("同 URL 历史案例概览", expanded=st.session_state.same_url_case_overview_expanded):
                selected_columns, table_height = _render_case_table_preferences(
                    table_name="历史案例",
                    column_key="same_url_case_table_columns",
                    height_key="same_url_case_table_height",
                    expanded_key="same_url_case_overview_expanded",
                    allowed_columns=["status", "assets", "case_id", "updated_at", "instruction"],
                    fallback_columns=SAME_URL_CASE_TABLE_DEFAULT_COLUMNS,
                )
                st.dataframe(
                    [
                        {
                            "status": str(candidate.metadata.get("status") or "未知"),
                            "assets": _case_assets_label(candidate),
                            "case_id": candidate.case_id,
                            "updated_at": str(candidate.metadata.get("updated_at") or "未知时间"),
                            "instruction": _case_instruction_text(candidate),
                        }
                        for candidate in same_url_cases
                    ],
                    hide_index=True,
                    column_order=selected_columns,
                    column_config=_case_table_column_config(),
                    height=table_height,
                    width="stretch",
                )
            selected_case_id = st.selectbox(
                "复用此 URL 的其他已保存用例",
                options=options,
                format_func=lambda case_id: _case_option_label(
                    next(candidate for candidate in same_url_cases if candidate.case_id == case_id)
                ),
            )
            selected_same_url_case = next(candidate for candidate in same_url_cases if candidate.case_id == selected_case_id)
            _render_case_details(
                selected_same_url_case,
                title="当前选中的同 URL 历史案例详情",
                key_prefix=f"same_url_case_detail_{artifact.case_id}",
                expanded=False,
            )
            if st.button("加载选中的用例"):
                selected_artifact = load_case_by_id(selected_case_id)
                if selected_artifact:
                    _apply_case_artifact(selected_artifact)
                    st.session_state.case_notice = (
                        f"已从 {selected_artifact.case_id} 加载资产。如果这份 plan/code 要复用于当前描述，请保存当前用例。"
                    )
                st.rerun()

        load_col, save_col = st.columns([1, 1])
        with load_col:
            if st.button("加载已保存用例", disabled=not artifact.exists):
                _apply_case_artifact(load_case(initial_url, instruction))
                st.rerun()
        with save_col:
            current_code = st.session_state.get("generated_code_editor", st.session_state.generated_code)
            save_block_reason = _case_save_block_reason(
                initial_url=initial_url,
                instruction=instruction,
                code=current_code,
            )
            if st.button(
                "保存当前用例",
                disabled=bool(save_block_reason),
                help=save_block_reason or "在最近一次 Runner PASS 后重新保存当前用例。",
            ):
                saved_artifact = _save_current_case(
                    initial_url=initial_url,
                    instruction=instruction,
                    provider=provider,
                    model=model,
                )
                if saved_artifact:
                    st.rerun()
            if save_block_reason:
                st.caption(save_block_reason)


def _provider_sidebar() -> tuple[str, str]:
    provider_options = llm_provider_ids()
    try:
        default_provider = configured_llm_provider()
    except ValueError:
        default_provider = "openai"
    if st.session_state.get("selected_provider") not in provider_options:
        st.session_state.selected_provider = default_provider if default_provider in provider_options else provider_options[0]

    with st.sidebar:
        st.caption("模型")
        selected_provider = st.selectbox(
            "模型提供商",
            options=provider_options,
            format_func=llm_provider_label,
            key="selected_provider",
        )
        model_key = f"model_{selected_provider}"
        st.session_state.setdefault(model_key, default_model_for_provider(selected_provider))
        selected_model = st.text_input(
            "模型名称",
            key=model_key,
        )
        selected_base_url = base_url_for_provider(selected_provider)
        if selected_base_url:
            st.caption(f"服务 Base URL：{selected_base_url}")
        st.divider()
        with st.expander("设置", expanded=False):
            st.caption("浏览器可见性")
            st.checkbox(
                "Planner 无头模式",
                key="planner_headless",
                help="控制 Planner 观察目标站点时使用的 Playwright MCP 浏览器是否无头运行。",
            )
            st.checkbox(
                "Generator 无头模式",
                key="generator_headless",
                help="控制 Generator 动态验证使用的 Playwright 浏览器是否无头运行。",
            )
            st.checkbox(
                "Runner 无头模式",
                key="runner_headless",
                help="控制点击运行 Runner 时 Playwright Test 浏览器是否无头运行。",
            )
            st.checkbox(
                "Healer 无头模式",
                key="healer_headless",
                help="控制 Healer 页中自动修复触发的 Runner 执行是否无头运行。",
            )
            st.divider()
            st.caption("工作流控制")
            st.caption("全自动 Agent")
            st.caption("只运行当前单个用例，按 Planner → Generator → Runner → Healer 闭环执行；用例拆分请使用独立功能。")
            st.checkbox(
                "全自动自动刷新",
                key="auto_agent_auto_refresh",
                help="开启后，全自动任务运行中页面会自动刷新状态。",
            )
            st.divider()
            st.caption("自动化测试平台写入")
            platform_writeback_enabled = st.checkbox(
                "启用平台用例写入",
                key="platform_writeback_enabled",
                help=(
                    "默认关闭。开启后，Full Agent 可在外部自动化测试平台创建 UI 用例并保存生成源码；"
                    "平台连接失败不会影响本地 Agent 结果。"
                ),
            )
            st.checkbox(
                "根据测试需求自动匹配平台场景",
                key="platform_auto_resolve",
                disabled=not platform_writeback_enabled,
                help="读取平台项目结构，并由当前 LLM 根据测试需求匹配项目、产品线和场景。",
            )
            st.text_input(
                "平台场景 ID（手工覆盖，可选）",
                key="platform_scenario_id",
                disabled=not platform_writeback_enabled,
                help="用于创建新的平台 UI 用例；填写后会跳过自动场景匹配。",
            )
            st.text_input(
                "已有平台用例 ID（可选）",
                key="platform_writeback_case_id",
                disabled=not platform_writeback_enabled,
                help="填写后不创建新用例，Generator 会把源码保存到该平台用例。",
            )
            st.divider()
            st.checkbox(
                "Planner探索模式",
                key="planner_explorer_enabled",
                help=(
                    "允许 Planner 使用用户提供的凭据登录、访问安全菜单/页面，并在写计划前采集快照。"
                    "是否允许业务数据变更由下方高权限 CRUD 测试模式控制。"
                ),
            )
            st.checkbox(
                "Generator动态验证",
                key="generator_live_verify_enabled",
                help=(
                    "在 Generator 阶段先运行一次渲染后的 Playwright Test，并允许一次 DSL 修复后再交给 Runner。"
                    "速度会慢一些，但能减少纯静态生成带来的问题。"
                ),
            )
            st.checkbox(
                "Generator 运行前需要人工确认",
                key="require_approval",
                help="开启后，Generator/Runner 会要求先在 Planner 中批准当前计划；高权限模式开启时不阻塞。",
            )
            st.divider()
            st.caption("权限")
            st.checkbox(
                "高权限 CRUD 测试模式",
                key="max_permission_mode",
                help=(
                    "开启后，Planner 可以执行测试目标中明确要求的新增、编辑、保存、提交、确认、发布、启用、禁用、删除等业务动作；"
                    "Architect 也会允许这些草案继续进入自动化流程。"
                ),
            )
            st.checkbox(
                "允许测试验证码/短信码",
                key="allow_security_challenges",
                help=(
                    "开启后，验证码、短信验证码、OTP、MFA 等不再作为内部能力阻塞。"
                    "如果测试目标里给了手机号或验证码，会直接作为本次测试值；环境变量仍可作为覆盖或兜底。"
                ),
            )
            st.divider()
            st.caption("前置节点")
            st.caption("复用由测试平台用例图提供；Agent 不保存本地 case、推荐相似用例或运行复用适配器。")
        st.caption("运行开关和权限在“设置”中调整；前置节点由测试平台传入。")
    _sync_runtime_permission_env()
    return selected_provider, selected_model


def _sync_runtime_permission_env() -> None:
    os.environ["AGENT_MAX_PERMISSION"] = "true" if st.session_state.get("max_permission_mode") else "false"
    os.environ["AGENT_ALLOW_SECURITY_CHALLENGES"] = (
        "true" if st.session_state.get("allow_security_challenges") else "false"
    )


def _render_steps(title: str, steps: list[str]) -> None:
    st.write(title)
    if steps:
        for index, step in enumerate(steps, start=1):
            st.write(f"{index}. {redact_sensitive_text(step)}")
    else:
        st.info("暂无步骤日志。")


def _tail(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return f"[truncated to last {max_chars} chars]\n{text[-max_chars:]}"


def _artifact_inventory(root_path: str, title: str) -> list[str]:
    if not root_path:
        return []

    root = Path(root_path)
    if not root.exists():
        return ["", f"{title}:", f"Root not found: {root}"]

    files = sorted((path for path in root.rglob("*") if path.is_file()), key=lambda path: str(path).lower())
    lines = ["", f"{title}:", f"Root: {root}"]
    for path in files[:MAX_ARTIFACT_INVENTORY_ITEMS]:
        try:
            relative = path.relative_to(root)
        except ValueError:
            relative = path
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        lines.append(f"- {relative} ({size} bytes)")
    if len(files) > MAX_ARTIFACT_INVENTORY_ITEMS:
        lines.append(f"- ... {len(files) - MAX_ARTIFACT_INVENTORY_ITEMS} more files")
    return lines


def _format_auto_heal_history(history: list[str] | None) -> list[str]:
    if not history:
        return []

    lines = ["", "Auto-heal history from earlier cycles:"]
    cleaned = [redact_sensitive_text(str(item).strip()) for item in history if str(item).strip()]
    lines.extend(f"- {item}" for item in cleaned[-MAX_AUTO_HEAL_HISTORY_ITEMS:])
    return lines


def _failure_triage_context_lines(triage: FailureTriageResult) -> list[str]:
    lines = [
        "",
        "Automated failure triage:",
        f"- Category: {triage.category}",
        f"- Confidence: {triage.confidence:.2f}",
        f"- Recommended action: {triage.recommended_action}",
        f"- Recommended owner: {triage.recommended_owner}",
        f"- Healer allowed: {triage.healer_allowed}",
        f"- Summary: {triage.summary}",
    ]
    if triage.reasons:
        lines.append("- Reasons:")
        lines.extend(f"  - {reason}" for reason in triage.reasons)
    if triage.evidence:
        lines.append("- Evidence snippets:")
        lines.extend(f"  - {snippet}" for snippet in triage.evidence)
    return lines


def _runner_failure_fingerprint(result: RunnerResult) -> str:
    parts = [
        result.error or "",
        result.summary or "",
    ]
    combined = "\n".join(part for part in (result.stdout, result.stderr) if part.strip())
    for line in combined.splitlines():
        stripped = line.strip()
        lower = stripped.lower()
        if stripped and any(marker in lower for marker in ("error:", "timeouterror", "strict mode", "not found", "could not find")):
            parts.append(stripped)
            break
    for line in combined.splitlines():
        stripped = line.strip()
        if "tests\\helpers" in stripped or "tests/helpers" in stripped or "helpers\\" in stripped or "helpers/" in stripped:
            parts.append(re.sub(r":\d+:\d+", ":line:col", stripped))
            break
    normalized = re.sub(r"\d{8,}[-\d]*", "<timestamp>", "\n".join(parts).lower())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _failure_context_from_runner(
    result: RunnerResult,
    *,
    runner_run_dir: str = "",
    auto_heal_history: list[str] | None = None,
) -> str:
    status = "PASS" if result.success else "FAIL"
    lines = [
        "Runner failure dossier:",
        "Use this dossier as the source of truth for Healer. The exact generated spec is provided separately to Healer.",
        "",
        f"Runner status: {status}",
        f"Runner exit code: {result.exit_code}",
        "",
        "Runner summary:",
        result.summary or "",
    ]
    if result.error:
        lines.extend(["", "Runner error:", result.error])
    if result.command:
        lines.extend(["", "Runner command:", " ".join(result.command)])
    if result.spec_path:
        lines.extend(["", "Runner spec path:", result.spec_path])
    if result.output_dir:
        lines.extend(["", "Playwright output directory:", result.output_dir])
    if runner_run_dir:
        lines.extend(["", "Saved Runner run artifact directory:", runner_run_dir])
    lines.extend(_format_auto_heal_history(auto_heal_history))
    if result.stdout:
        lines.extend(["", "Runner stdout:", _tail(result.stdout, MAX_FAILURE_STDIO_CHARS)])
    if result.stderr:
        lines.extend(["", "Runner stderr:", _tail(result.stderr, MAX_FAILURE_STDIO_CHARS)])
    if result.trace_paths:
        lines.extend(["", "Runner trace files:"])
        lines.extend(f"- {path}" for path in result.trace_paths)
    if result.screenshots:
        lines.extend(["", "Runner screenshots:"])
        lines.extend(f"- {path}" for path in result.screenshots)
    if result.error_context_paths:
        lines.extend(["", "Runner Playwright error contexts:"])
        lines.extend(f"- {path}" for path in result.error_context_paths)
    for index, text in enumerate(result.error_context_texts[:3], start=1):
        lines.extend(
            [
                "",
                f"Playwright error context {index} (page snapshot, call log, and stack context):",
                _tail(text, MAX_FAILURE_CONTEXT_CHARS),
            ]
        )
    lines.extend(_artifact_inventory(result.output_dir, "Playwright output directory inventory"))
    lines.extend(_artifact_inventory(runner_run_dir, "Saved run artifact directory inventory"))
    if result.steps:
        lines.extend(["", "Runner recent steps:"])
        lines.extend(f"- {step}" for step in result.steps[-20:])
    return redact_sensitive_text("\n".join(lines).strip())


def _append_failure_triage_context(failure_context: str, triage: FailureTriageResult) -> str:
    return redact_sensitive_text(
        "\n".join([failure_context.strip(), *_failure_triage_context_lines(triage)]).strip()
    )


def _current_failure_triage() -> FailureTriageResult | None:
    if not st.session_state.failure_triage_category:
        return None
    return FailureTriageResult(
        category=st.session_state.failure_triage_category,
        confidence=float(st.session_state.failure_triage_confidence or 0.0),
        summary=st.session_state.failure_triage_summary,
        recommended_action=st.session_state.failure_triage_recommended_action,
        recommended_owner=st.session_state.failure_triage_recommended_owner,
        healer_allowed=bool(st.session_state.failure_triage_healer_allowed),
        should_rerun_planner=bool(st.session_state.failure_triage_should_rerun_planner),
        should_rerun_generator=bool(st.session_state.failure_triage_should_rerun_generator),
        requires_codebase_change=bool(st.session_state.failure_triage_requires_codebase_change),
        is_environment_blocker=bool(st.session_state.failure_triage_is_environment_blocker),
        reasons=list(st.session_state.failure_triage_reasons or []),
        evidence=list(st.session_state.failure_triage_evidence or []),
        steps=list(st.session_state.failure_triage_steps or []),
    )


def _strip_markdown_image_lines(markdown: str) -> str:
    return re.sub(r"(?m)^!\[[^\]]*\]\([^)]+\)\s*$\n?", "", markdown)


def _existing_image_paths(paths: list[str], *, limit: int = 12) -> list[str]:
    existing: list[str] = []
    for raw_path in paths:
        path = Path(str(raw_path))
        if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
            existing.append(str(path))
        if len(existing) >= limit:
            break
    return existing


def _render_runner_report() -> None:
    report = st.session_state.runner_report_markdown.strip()
    if not report:
        return

    st.subheader("中文测试报告")
    if st.session_state.runner_report_path:
        st.caption(f"报告文件：{st.session_state.runner_report_path}")
    st.markdown(redact_sensitive_text(_strip_markdown_image_lines(report)))

    screenshots = _existing_image_paths(st.session_state.runner_screenshots)
    if screenshots:
        st.markdown("#### 报告截图")
        for path in screenshots:
            st.image(path, caption=Path(path).name, width="stretch")


def _render_failure_triage() -> None:
    triage = _current_failure_triage()
    if not triage:
        return

    st.markdown("**自动失败归因**")
    if triage.healer_allowed:
        st.info(
            f"{triage.summary}\n\n推荐处理：`{triage.recommended_action}` "
            f"（{triage.recommended_owner}，置信度 {triage.confidence:.2f}）。"
        )
    else:
        st.warning(
            f"{triage.summary}\n\n推荐处理：`{triage.recommended_action}` "
            f"（{triage.recommended_owner}，置信度 {triage.confidence:.2f}）。"
            "Healer 不是这类失败的主要修复路径。"
        )
    if triage.reasons:
        with st.expander("归因原因"):
            for reason in triage.reasons:
                st.write(f"- {reason}")
    if triage.evidence:
        with st.expander("归因证据片段"):
            st.code("\n".join(triage.evidence), language="text")


def _render_runner_result() -> None:
    if st.session_state.runner_success is None:
        st.info("Runner 尚未运行。")
        return

    if st.session_state.runner_success:
        st.success("测试通过：Runner 已完成 Playwright Test 执行，全部断言通过。")
    else:
        st.error(
            _format_agent_failure(
                "测试未通过：Runner 执行失败或未能启动，请查看下方中文测试报告和证据。",
                failed_stage="Runner",
            )
        )

    if st.session_state.runner_summary:
        st.markdown(redact_sensitive_text(st.session_state.runner_summary))
    if st.session_state.runner_error:
        st.warning(_format_agent_failure(st.session_state.runner_error, failed_stage="Runner"))
    if not st.session_state.runner_success:
        _render_failure_triage()
    _render_runner_report()
    st.caption(f"退出码：{st.session_state.runner_exit_code}")
    if st.session_state.runner_spec_path:
        st.caption(f"Spec 文件：{st.session_state.runner_spec_path}")
    if st.session_state.runner_output_dir:
        st.caption(f"Playwright 输出目录：{st.session_state.runner_output_dir}")
    if st.session_state.last_runner_run_dir:
        st.caption(f"运行产物目录：{st.session_state.last_runner_run_dir}")
    if st.session_state.runner_command:
        with st.expander("Runner 命令"):
            st.code(" ".join(st.session_state.runner_command), language="text")
    if st.session_state.runner_stdout:
        with st.expander("Runner 标准输出"):
            st.code(redact_sensitive_text(st.session_state.runner_stdout), language="text")
    if st.session_state.runner_stderr:
        with st.expander("Runner 错误输出"):
            st.code(redact_sensitive_text(st.session_state.runner_stderr), language="text")
    if (
        st.session_state.runner_trace_paths
        or st.session_state.runner_screenshots
        or st.session_state.runner_videos
        or st.session_state.runner_error_context_paths
    ):
        with st.expander("Runner 证据"):
            for path in st.session_state.runner_trace_paths:
                st.write(f"Trace 文件：{path}")
            for path in st.session_state.runner_screenshots:
                if Path(str(path)).is_file():
                    st.image(str(path), caption=Path(str(path)).name, width="stretch")
                else:
                    st.write(f"截图：{path}")
            for path in st.session_state.runner_videos:
                st.write(f"视频：{path}")
            for path in st.session_state.runner_error_context_paths:
                st.write(f"错误上下文：{path}")
    _render_steps("Runner 步骤：", st.session_state.runner_steps)


def _apply_service_case_state_to_ui(state: CaseState) -> None:
    if state.plan_markdown.strip():
        st.session_state.plan_text = state.plan_markdown
        st.session_state.plan_approved = True
        st.session_state.approved_plan_snapshot = state.plan_markdown
        st.session_state._sync_plan_editor = True
    if state.generated_code.strip():
        st.session_state.generated_code = state.generated_code
        st.session_state.generated_code_origin = state.generated_code_origin or "restored"
        st.session_state._sync_generated_code_editor = True
    if state.action_dsl.strip():
        st.session_state.generator_action_dsl = state.action_dsl
    if state.failure_context.strip():
        st.session_state.failure_context = state.failure_context
        st.session_state._sync_failure_context_editor = True
    if state.healed_code.strip():
        st.session_state.healed_code = state.healed_code
        st.session_state._sync_healed_code_editor = True
    runner_result = state.runner_result or {}
    if runner_result:
        st.session_state.runner_success = runner_result.get("success")
        st.session_state.runner_summary = str(runner_result.get("summary") or "")
        st.session_state.runner_error = str(runner_result.get("error") or "")
        st.session_state.runner_steps = list(runner_result.get("steps") or [])
        st.session_state.runner_exit_code = runner_result.get("exit_code")
        st.session_state.runner_command = list(runner_result.get("command") or [])
        st.session_state.runner_spec_path = str(runner_result.get("spec_path") or "")
        st.session_state.runner_output_dir = str(runner_result.get("output_dir") or "")
        st.session_state.runner_stdout = str(runner_result.get("stdout") or "")
        st.session_state.runner_stderr = str(runner_result.get("stderr") or "")
        st.session_state.runner_trace_paths = list(runner_result.get("trace_paths") or [])
        st.session_state.runner_screenshots = list(runner_result.get("screenshots") or [])
        st.session_state.runner_videos = list(runner_result.get("videos") or [])
        st.session_state.runner_error_context_paths = list(runner_result.get("error_context_paths") or [])
        st.session_state.runner_error_context_texts = list(runner_result.get("error_context_texts") or [])
        st.session_state.runner_report_markdown = str(runner_result.get("report_markdown") or "")
        st.session_state.runner_report_path = str(runner_result.get("report_path") or state.report_path or "")
        if st.session_state.runner_report_path:
            st.session_state.last_runner_run_dir = str(Path(st.session_state.runner_report_path).parent)
        if st.session_state.runner_success:
            st.session_state.runner_success_case_id = state.case_id
            st.session_state.runner_success_code_snapshot = state.generated_code
            st.session_state.runner_success_run_dir = st.session_state.last_runner_run_dir
        else:
            _clear_runner_pass_snapshot()


def _start_auto_agent_run(*, initial_url: str, instruction: str, provider: str, model: str) -> None:
    _clear_case_assets_from_state()
    service = get_default_service()
    platform_case_id = str(st.session_state.get("platform_writeback_case_id") or "").strip()
    local_case_id = str(st.session_state.get("current_case_id") or "").strip()
    if not local_case_id:
        local_case_id = case_id_for(initial_url, instruction)
    response = service.start_full_agent_run(
        FullAgentRunRequest(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=provider,
            llm_model=model,
            case_id=local_case_id,
            platform_scenario_id=str(st.session_state.get("platform_scenario_id") or "").strip(),
            platform_case_id=platform_case_id,
            platform_writeback_case_id=platform_case_id,
            platform_writeback_enabled=bool(
                st.session_state.get("platform_writeback_enabled", False)
            ),
            platform_auto_resolve=bool(st.session_state.get("platform_auto_resolve", True)),
            browser_headless=st.session_state.runner_headless,
            planner_explorer_enabled=st.session_state.planner_explorer_enabled,
            generator_live_verify=st.session_state.generator_live_verify_enabled,
            auto_heal=True,
            closed_loop_required=True,
            require_architect_approval=False,
            allow_planner_recovery_fallback=True,
            max_permission_mode=st.session_state.get("max_permission_mode", False),
            allow_security_challenges=st.session_state.get("allow_security_challenges", False),
        )
    )
    st.session_state.auto_agent_job_id = response.job_id
    st.session_state.auto_agent_case_id = response.case_id
    st.session_state.auto_agent_status_payload = response.model_dump()
    st.session_state.auto_agent_result = {}
    st.session_state.auto_agent_error = ""


def _refresh_auto_agent_state(*, apply_completed_case: bool = True) -> dict[str, Any]:
    job_id = st.session_state.get("auto_agent_job_id", "")
    if not job_id:
        return {}
    service = get_default_service()
    try:
        job = service.get_job_status(job_id)
    except Exception as exc:
        st.session_state.auto_agent_error = f"{type(exc).__name__}: {exc}"
        return {}
    payload = job.model_dump()
    st.session_state.auto_agent_status_payload = payload
    st.session_state.auto_agent_result = payload.get("result") or {}
    if job.case_id:
        st.session_state.auto_agent_case_id = job.case_id
    if apply_completed_case and job.status in {"completed", "failed"} and job.case_id:
        try:
            _apply_service_case_state_to_ui(service.get_case_state(job.case_id))
        except Exception as exc:
            st.session_state.auto_agent_error = f"Could not load final case state: {type(exc).__name__}: {exc}"
    return payload


def _auto_event_message_zh(message: str) -> str:
    mappings = {
        "Job queued.": "任务已排队。",
        "Job started.": "任务已启动。",
        "Job completed.": "任务已完成。",
        "Job failed.": "任务执行失败。",
        "Full-auto report written.": "全自动总报告已生成。",
        "Architect is drafting suite and case candidates.": "Architect 正在拆分套件和用例候选。",
        "Architect finished.": "Architect 已完成。",
        "Planner is observing the target and drafting a plan.": "Planner 正在观察目标页面并生成计划。",
        "Planner finished.": "Planner 已完成。",
        "Generator is creating Action DSL and Playwright code.": "Generator 正在生成 Action DSL 和 Playwright 代码。",
        "Generator finished.": "Generator 已完成。",
        "Runner is executing Playwright Test.": "Runner 正在执行 Playwright 测试。",
        "Runner finished.": "Runner 已完成。",
        "Full-auto execution stopped on first failed item.": "全自动流程已在第一个失败项后停止。",
        "Full-auto Agent is selecting route assets and deciding whether generation is needed.": "全自动 Agent 正在选择全局节点，并判断是否需要 Planner/Generator。",
        "No full route-asset coverage found; running Architect to split the goal.": "没有找到能完整覆盖目标的全局节点，开始运行 Architect 拆分目标。",
    }
    if message in mappings:
        return mappings[message]
    if message.startswith("Architect produced ") and "Full-auto is now building one cumulative suite pipeline" in message:
        count = message.removeprefix("Architect produced ").split(" runnable item(s)", 1)[0]
        return f"Architect 生成 {count} 个可执行项；全自动将构建一条累计套件流水线，避免每个前缀重复执行。"
    if message.startswith("Preparing pipeline item "):
        match = re.search(r"Preparing pipeline item\s+(\d+)/(\d+):\s*([a-z_]+)\s+([^\.]+)", message)
        if match:
            return f"准备流水线项 {match.group(1)}/{match.group(2)}：{match.group(3)} {match.group(4)}。可复用前缀会作为产物加载，不再重新生成。"
    if message.startswith("Global route assets fully cover "):
        match = re.search(r"Global route assets fully cover\s+([a-z_]+)\s+([^;]+);", message)
        if match:
            return f"全局节点已完整覆盖 {match.group(1)} {match.group(2)}；本流水线片段跳过 Planner 和 Generator。"
    if message.startswith("All pipeline segments are ready. Runner will now execute one cumulative"):
        return "所有流水线片段已准备完成。Runner 将从头到最终目标执行一次累计 Playwright 流程。"
    if message == "Full-auto suite pipeline report generated.":
        return "全自动套件流水线报告已生成。"
    if message.startswith("Resolved route assets for "):
        return message.replace("Resolved route assets for ", "已为执行项匹配全局节点：").replace("; coverage=", "；覆盖评分=")
    if message.startswith("Architect produced ") and " runnable item(s); full-auto execution is starting." in message:
        count = message.removeprefix("Architect produced ").replace(" runnable item(s); full-auto execution is starting.", "")
        return f"Architect 生成 {count} 个可执行项，全自动开始逐项执行。"
    if message.startswith("Running auto item "):
        return message.replace("Running auto item ", "执行自动项 ").replace(": route ", "：共享路径 ").replace(": draft ", "：草案用例 ")
    if message.startswith("Matched global route assets fully cover the requested goal;"):
        return "已找到完整覆盖当前目标的全局节点；跳过 Architect、Planner 和 Generator，直接运行完整 Runner。"
    if message.startswith("Architect did not return a suite;"):
        return "Architect 未返回套件，退回单用例 Planner -> Generator -> Runner 流程。"
    if message.startswith("Route asset chain fully covers "):
        return message.replace(
            "Route asset chain fully covers ",
            "全局节点链已完整覆盖执行项 ",
        ).replace(
            "; Planner and Generator are skipped, Runner will execute the full generated Playwright code.",
            "；已跳过 Planner 和 Generator，Runner 会从头执行完整 Playwright 代码。",
        )
    return message


def _auto_status_zh(status: str) -> str:
    return {
        "queued": "排队中",
        "running": "运行中",
        "waiting_approval": "等待确认",
        "completed": "已完成",
        "failed": "失败",
    }.get(status, status or "-")


def _auto_status_with_verdict(payload: dict[str, Any]) -> str:
    status = str(payload.get("status") or "")
    label = _auto_status_zh(status)
    result = payload.get("result")
    if status == "completed" and isinstance(result, dict):
        if result.get("success") is True:
            return f"{label} / 测试通过"
        if result.get("success") is False:
            return f"{label} / 测试失败"
    return label


def _auto_stage_zh(stage: str) -> str:
    return {
        "queued": "排队",
        "full_agent": "全自动编排",
        "architect": "Architect",
        "route_assets": "全局节点",
        "architect_review": "Architect确认",
        "planner": "Planner",
        "generator": "Generator",
        "runner": "Runner",
        "healer": "Healer",
        "report": "报告",
        "completed": "完成",
        "failed": "失败",
    }.get(stage, stage or "-")


def _auto_level_zh(level: str) -> str:
    return {
        "info": "信息",
        "warning": "警告",
        "error": "错误",
    }.get(level, level or "-")


def _auto_item_kind_zh(kind: str) -> str:
    return {
        "case": "用例",
        "direct_case": "直接用例",
        "route": "共享路径",
        "draft": "草案用例",
    }.get(kind, kind or "-")


def _auto_execution_path_zh(path: str) -> str:
    return {
        "route_asset_direct_runner": "复用全局节点，直接运行 Runner",
        "planner_generator_runner": "Planner + Generator + Runner",
        "route_asset_pipeline_segment": "复用全局节点流水线片段",
        "planner_generator_pipeline_segment": "Planner/Generator 增量流水线片段",
    }.get(path, path or "-")


def _auto_item_final_label(item: dict[str, Any]) -> str:
    if item.get("blocked_by_pipeline_failure"):
        return "未执行"
    value = item.get("final_success")
    if value is True:
        return "通过"
    if value is False:
        return "未通过"
    return "未执行"


def _auto_item_healer_label(item: dict[str, Any]) -> str:
    if item.get("blocked_by_pipeline_failure"):
        return str(item.get("blocked_reason") or "被套件流水线失败阻塞，未单独执行")
    if item.get("healer_attempted"):
        return "已运行"
    return str(item.get("healer_skip_reason") or "未触发")


def _auto_suite_id_from_payload(payload: dict[str, Any]) -> str:
    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    refs = payload.get("artifact_refs") if isinstance(payload.get("artifact_refs"), dict) else {}
    return str(result.get("suite_id") or payload.get("suite_id") or refs.get("suite_id") or "")


def _auto_current_pipeline_item(payload: dict[str, Any]) -> tuple[int, int, str, str]:
    events = payload.get("events") or []
    for item in reversed(events):
        message = str(item.get("message") or "")
        match = re.search(r"准备流水线项\s+(\d+)/(\d+)：\s*([a-z_]+)\s+([^。]+)", message)
        if not match:
            match = re.search(r"Preparing pipeline item\s+(\d+)/(\d+):\s*([a-z_]+)\s+([^\.]+)", message)
        if match:
            return int(match.group(1)), int(match.group(2)), match.group(3).strip(), match.group(4).strip()
    return 0, 0, "", ""


def _auto_suite_item_rows(suite: TestSuiteDraft, payload: dict[str, Any]) -> list[dict[str, object]]:
    current_index, current_total, current_kind, current_id = _auto_current_pipeline_item(payload)
    rows: list[dict[str, object]] = []
    fallback_order = 0
    for route in suite.route_fragments:
        fallback_order += 1
        is_current = current_kind == "route" and current_id == route.route_id
        has_plan = bool(route.plan_markdown.strip())
        has_dsl = bool(route.action_dsl.strip())
        has_code = bool(route.generated_code.strip())
        rows.append(
            {
                "类型": "共享路径",
                "序号": route.execution_order or fallback_order,
                "ID": route.route_id,
                "标题/目标": redact_sensitive_text(route.title or route.instruction)[:180],
                "状态": _artifact_status_label(route.status, has_plan=has_plan, has_dsl=has_dsl, has_code=has_code),
                "当前处理": f"{current_index}/{current_total}" if is_current and current_total else ("是" if is_current else ""),
                "失败摘要": redact_sensitive_text(route.last_error)[:220],
                "依赖路径": route.depends_on_route,
                "依赖用例": "",
                "已匹配全局节点": " -> ".join(route.depends_on_assets),
                "已有计划": has_plan,
                "已有 DSL": has_dsl,
                "已有代码": has_code,
                "最近错误": redact_sensitive_text(route.last_error)[:180],
            }
        )
    for draft in suite.drafts:
        fallback_order += 1
        is_current = current_kind == "draft" and current_id == draft.draft_id
        has_plan = bool(draft.plan_markdown.strip() or draft.related_verified_case_ids or draft.verified_case_id)
        has_dsl = bool(draft.action_dsl.strip())
        has_code = bool(draft.generated_code.strip() or draft.verified_case_id)
        rows.append(
            {
                "类型": "用例草案",
                "序号": draft.execution_order or fallback_order,
                "ID": draft.draft_id,
                "标题/目标": redact_sensitive_text(draft.title or draft.instruction)[:180],
                "状态": _artifact_status_label(draft.status, has_plan=has_plan, has_dsl=has_dsl, has_code=has_code),
                "当前处理": f"{current_index}/{current_total}" if is_current and current_total else ("是" if is_current else ""),
                "失败摘要": redact_sensitive_text(draft.last_error)[:220],
                "依赖路径": draft.depends_on_route or draft.covered_by_route,
                "依赖用例": ", ".join(draft.depends_on_drafts),
                "已匹配全局节点": " -> ".join(draft.depends_on_assets),
                "已有计划": has_plan,
                "已有 DSL": has_dsl,
                "已有代码": has_code,
                "最近错误": redact_sensitive_text(draft.last_error)[:180],
            }
        )
    return sorted(rows, key=lambda row: int(row.get("序号") or 0))


def _auto_suite_order_editor_rows(suite: TestSuiteDraft) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    fallback_order = 0
    for route in suite.route_fragments:
        fallback_order += 1
        rows.append(
            {
                "执行顺序": route.execution_order or fallback_order,
                "类型": "共享路径",
                "ID": route.route_id,
                "标题/目标": redact_sensitive_text(route.title or route.instruction)[:180],
                "依赖路径": route.depends_on_route,
                "依赖用例": "",
            }
        )
    for draft in suite.drafts:
        fallback_order += 1
        rows.append(
            {
                "执行顺序": draft.execution_order or fallback_order,
                "类型": "用例草案",
                "ID": draft.draft_id,
                "标题/目标": redact_sensitive_text(draft.title or draft.instruction)[:180],
                "依赖路径": draft.depends_on_route or draft.covered_by_route,
                "依赖用例": ", ".join(draft.depends_on_drafts),
            }
        )
    return sorted(rows, key=lambda row: int(row.get("执行顺序") or 0))


def _coerce_execution_order(value: object, fallback: int) -> int:
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        number = fallback
    return max(1, number)


def _auto_suite_order_patches(rows: list[dict[str, object]]) -> tuple[list[SuiteItemPatchRequest], list[SuiteItemPatchRequest]]:
    route_patches: list[SuiteItemPatchRequest] = []
    draft_patches: list[SuiteItemPatchRequest] = []
    for fallback, row in enumerate(rows, start=1):
        item_id = str(row.get("ID") or "").strip()
        if not item_id:
            continue
        patch = SuiteItemPatchRequest(
            item_id=item_id,
            execution_order=_coerce_execution_order(row.get("执行顺序"), fallback),
        )
        if str(row.get("类型") or "") == "共享路径":
            route_patches.append(patch)
        else:
            draft_patches.append(patch)
    return route_patches, draft_patches


def _render_auto_suite_order_editor(suite: TestSuiteDraft, *, key_prefix: str) -> None:
    with st.expander("手动调整执行顺序", expanded=False):
        st.caption("修改“执行顺序”后保存；全自动流水线会按这个全局顺序执行共享路径和用例草案。")
        order_rows = _auto_suite_order_editor_rows(suite)
        edited_order = st.data_editor(
            order_rows,
            hide_index=True,
            width="stretch",
            height=min(360, 92 + 42 * max(1, len(order_rows))),
            key=f"{key_prefix}_order_editor_{suite.suite_id}_{suite.updated_at}",
            disabled=["类型", "ID", "标题/目标", "依赖路径", "依赖用例"],
            column_config={
                "执行顺序": st.column_config.NumberColumn("执行顺序", min_value=1, step=1),
                "标题/目标": st.column_config.TextColumn("标题/目标", width="large"),
            },
        )
        if st.button("保存执行顺序", key=f"{key_prefix}_save_order_{suite.suite_id}"):
            try:
                route_patches, draft_patches = _auto_suite_order_patches(_edited_table_records(edited_order))
                get_default_service().update_suite_items(
                    SuiteUpdateRequest(
                        suite_id=suite.suite_id,
                        routes=route_patches,
                        drafts=draft_patches,
                        max_permission_mode=st.session_state.get("max_permission_mode", False),
                    )
                )
                st.success("执行顺序已保存。")
                st.rerun()
            except Exception as exc:
                st.error(
                    _format_agent_failure(
                        f"保存执行顺序失败：{type(exc).__name__}: {exc}",
                        failed_stage="全自动 Agent",
                    )
                )


def _render_auto_suite_breakdown(payload: dict[str, Any]) -> None:
    suite_id = _auto_suite_id_from_payload(payload)
    if not suite_id:
        return
    suite = load_suite_by_id(suite_id)
    if not suite:
        st.caption(f"Architect 套件 {suite_id} 已登记，但本地套件文件还没有写入完成。")
        return
    rows = _auto_suite_item_rows(suite, payload)
    if not rows:
        return
    with st.expander("Architect 拆分与流水线复用", expanded=True):
        st.caption(
            f"套件 ID：{suite.suite_id}；共享路径 {len(suite.route_fragments)} 条；用例草案 {len(suite.drafts)} 条。"
        )
        st.dataframe(
            rows,
            hide_index=True,
            width="stretch",
            height=min(460, 88 + 36 * len(rows)),
        )
        _render_auto_suite_order_editor(suite, key_prefix="auto_suite_breakdown")
        failed_rows = [row for row in rows if str(row.get("失败摘要") or "").strip()]
        if failed_rows:
            st.error(
                _format_agent_failure(
                    "当前套件存在失败项。失败阶段和原因如下，后续流水线已停止，Runner 未启动或未能证明后续项。",
                    failed_stage="全自动 Agent",
                )
            )
            st.dataframe(
                [
                    {
                        "类型": row.get("类型", ""),
                        "ID": row.get("ID", ""),
                        "标题/目标": row.get("标题/目标", ""),
                        "当前处理": row.get("当前处理", ""),
                        "状态": row.get("状态", ""),
                        "失败摘要": row.get("失败摘要", ""),
                    }
                    for row in failed_rows
                ],
                hide_index=True,
                width="stretch",
                height=min(220, 76 + 38 * len(failed_rows)),
            )


def _auto_review_route_editor_rows(suite: TestSuiteDraft) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index, route in enumerate(suite.route_fragments, start=1):
        rows.append(
            {
                "删除": False,
                "执行顺序": route.execution_order or index,
                "ID": route.route_id,
                "标题": route.title,
                "目标说明": route.instruction,
                "依赖路径": route.depends_on_route,
                "依赖资产": "\n".join(route.depends_on_assets),
                "起点": route.start,
                "终点": route.end,
                "检查URL": route.checkpoint.url_hint,
                "可见文本": "\n".join(route.checkpoint.visible_texts),
                "检查备注": route.checkpoint.notes,
                "状态": route.status,
            }
        )
    return rows


def _auto_review_draft_editor_rows(suite: TestSuiteDraft) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    route_count = len(suite.route_fragments)
    for index, draft in enumerate(suite.drafts, start=1):
        rows.append(
            {
                "删除": False,
                "执行顺序": draft.execution_order or route_count + index,
                "ID": draft.draft_id,
                "标题": draft.title,
                "目标说明": draft.instruction,
                "依赖路径": draft.depends_on_route,
                "依赖用例": "\n".join(draft.depends_on_drafts),
                "依赖资产": "\n".join(draft.depends_on_assets),
                "起始状态": draft.starts_from,
                "优先级": draft.priority,
                "风险": draft.risk_level,
                "可自动化": draft.automatable,
                "需要确认": draft.requires_human_confirmation,
                "成功标准": "\n".join(draft.success_criteria),
                "状态": draft.status,
            }
        )
    return rows


def _auto_editor_bool(value: object) -> bool:
    if value is True:
        return True
    if value is False or value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on", "是"}
    try:
        if value != value:
            return False
    except Exception:
        pass
    return bool(value)


def _auto_review_route_patches(rows: list[dict[str, object]]) -> tuple[list[SuiteItemPatchRequest], list[str]]:
    patches: list[SuiteItemPatchRequest] = []
    delete_ids: list[str] = []
    for row in rows:
        item_id = str(row.get("ID") or "").strip()
        if _auto_editor_bool(row.get("删除")):
            if item_id:
                delete_ids.append(item_id)
            continue
        title = str(row.get("标题") or "").strip()
        instruction = str(row.get("目标说明") or "").strip()
        if not item_id and not (title or instruction):
            continue
        patches.append(
            SuiteItemPatchRequest(
                item_id=item_id,
                execution_order=_coerce_execution_order(row.get("执行顺序"), len(patches) + len(delete_ids) + 1),
                title=title or None,
                instruction=instruction or None,
                status=str(row.get("状态") or "draft").strip() or "draft",
                depends_on_route=str(row.get("依赖路径") or "").strip(),
                depends_on_assets=_comma_or_line_values(str(row.get("依赖资产") or "")),
                start=str(row.get("起点") or "").strip(),
                end=str(row.get("终点") or "").strip(),
                checkpoint_url_hint=str(row.get("检查URL") or "").strip(),
                checkpoint_visible_texts=_comma_or_line_values(str(row.get("可见文本") or "")),
                checkpoint_notes=str(row.get("检查备注") or "").strip(),
            )
        )
    return patches, delete_ids


def _auto_review_draft_patches(rows: list[dict[str, object]]) -> tuple[list[SuiteItemPatchRequest], list[str]]:
    patches: list[SuiteItemPatchRequest] = []
    delete_ids: list[str] = []
    for row in rows:
        item_id = str(row.get("ID") or "").strip()
        if _auto_editor_bool(row.get("删除")):
            if item_id:
                delete_ids.append(item_id)
            continue
        title = str(row.get("标题") or "").strip()
        instruction = str(row.get("目标说明") or "").strip()
        if not item_id and not (title or instruction):
            continue
        patches.append(
            SuiteItemPatchRequest(
                item_id=item_id,
                execution_order=_coerce_execution_order(row.get("执行顺序"), len(patches) + len(delete_ids) + 1),
                title=title or None,
                instruction=instruction or None,
                status=str(row.get("状态") or "draft").strip() or "draft",
                depends_on_route=str(row.get("依赖路径") or "").strip(),
                depends_on_drafts=_comma_or_line_values(str(row.get("依赖用例") or "")),
                depends_on_assets=_comma_or_line_values(str(row.get("依赖资产") or "")),
                starts_from=str(row.get("起始状态") or "").strip(),
                priority=str(row.get("优先级") or "P1").strip() or "P1",
                risk_level=str(row.get("风险") or "readonly").strip() or "readonly",
                automatable=_auto_editor_bool(row.get("可自动化")),
                requires_human_confirmation=_auto_editor_bool(row.get("需要确认")),
                success_criteria=_split_lines(str(row.get("成功标准") or "")) or ["完成目标中的可见结果验证。"],
            )
        )
    return patches, delete_ids


def _render_auto_suite_review_controls(payload: dict[str, Any]) -> None:
    suite_id = _auto_suite_id_from_payload(payload)
    job_id = str(payload.get("job_id") or st.session_state.get("auto_agent_job_id") or "")
    if not suite_id or not job_id:
        return
    suite = load_suite_by_id(suite_id)
    if not suite:
        st.warning(f"等待确认的套件 {suite_id} 暂时无法读取。")
        return

    st.warning("Architect 拆分已完成，当前任务暂停在人工确认点。确认前不会继续 Planner/Generator/Runner。")
    if st.button("同步到 Architect 编辑区", key=f"auto_review_load_architect_{suite_id}"):
        _store_architect_suite(suite)
        st.session_state.workflow_stage = "architect"
        st.rerun()

    route_rows = _auto_review_route_editor_rows(suite)
    draft_rows = _auto_review_draft_editor_rows(suite)
    with st.expander("编辑共享路径", expanded=True):
        edited_routes = st.data_editor(
            route_rows,
            hide_index=True,
            width="stretch",
            height=min(340, 92 + 42 * max(1, len(route_rows))),
            num_rows="dynamic",
            key=f"auto_route_review_editor_{suite.suite_id}_{suite.updated_at}",
            column_config={
                "删除": st.column_config.CheckboxColumn("删除"),
                "执行顺序": st.column_config.NumberColumn("执行顺序", min_value=1, step=1),
                "目标说明": st.column_config.TextColumn("目标说明", width="large"),
                "状态": st.column_config.SelectboxColumn(
                    "状态",
                    options=["draft", "approved", "queued", "loaded", "planned", "generated", "runner_passed", "saved_verified", "verified", "failed", "rejected"],
                ),
            },
        )
    with st.expander("编辑用例草案", expanded=True):
        edited_drafts = st.data_editor(
            draft_rows,
            hide_index=True,
            width="stretch",
            height=min(420, 92 + 42 * max(1, len(draft_rows))),
            num_rows="dynamic",
            key=f"auto_draft_review_editor_{suite.suite_id}_{suite.updated_at}",
            column_config={
                "删除": st.column_config.CheckboxColumn("删除"),
                "执行顺序": st.column_config.NumberColumn("执行顺序", min_value=1, step=1),
                "目标说明": st.column_config.TextColumn("目标说明", width="large"),
                "优先级": st.column_config.SelectboxColumn("优先级", options=["P0", "P1", "P2"]),
                "风险": st.column_config.SelectboxColumn("风险", options=["readonly", "state_changing", "destructive", "blocked"]),
                "可自动化": st.column_config.CheckboxColumn("可自动化"),
                "需要确认": st.column_config.CheckboxColumn("需要确认"),
                "状态": st.column_config.SelectboxColumn(
                    "状态",
                    options=["draft", "approved", "queued", "loaded", "planned", "generated", "route_covered", "runner_passed", "saved_verified", "verified", "failed", "rejected"],
                ),
            },
        )

    action_cols = st.columns([1, 1, 2])
    with action_cols[0]:
        if st.button("保存拆分修改", key=f"auto_save_suite_review_{suite_id}"):
            try:
                route_patches, delete_route_ids = _auto_review_route_patches(_edited_table_records(edited_routes))
                draft_patches, delete_draft_ids = _auto_review_draft_patches(_edited_table_records(edited_drafts))
                get_default_service().update_suite_items(
                    SuiteUpdateRequest(
                        suite_id=suite_id,
                        routes=route_patches,
                        drafts=draft_patches,
                        delete_route_ids=delete_route_ids,
                        delete_draft_ids=delete_draft_ids,
                        max_permission_mode=st.session_state.get("max_permission_mode", False),
                    )
                )
                st.success("拆分修改已保存。")
                st.rerun()
            except Exception as exc:
                st.error(
                    _format_agent_failure(
                        f"保存失败：{type(exc).__name__}: {exc}",
                        failed_stage="全自动 Agent",
                    )
                )
    with action_cols[1]:
        if st.button("批准并继续", type="primary", key=f"auto_continue_suite_review_{suite_id}"):
            try:
                route_patches, delete_route_ids = _auto_review_route_patches(_edited_table_records(edited_routes))
                draft_patches, delete_draft_ids = _auto_review_draft_patches(_edited_table_records(edited_drafts))
                get_default_service().update_suite_items(
                    SuiteUpdateRequest(
                        suite_id=suite_id,
                        routes=route_patches,
                        drafts=draft_patches,
                        delete_route_ids=delete_route_ids,
                        delete_draft_ids=delete_draft_ids,
                        max_permission_mode=st.session_state.get("max_permission_mode", False),
                    )
                )
                get_default_service().continue_full_agent_run(
                    FullAgentContinueRequest(
                        job_id=job_id,
                        suite_id=suite_id,
                        approve_suite=True,
                        max_permission_mode=st.session_state.get("max_permission_mode", False),
                    )
                )
                st.success("已批准拆分，继续执行全自动流程。")
                st.rerun()
            except Exception as exc:
                st.error(
                    _format_agent_failure(
                        f"继续失败：{type(exc).__name__}: {exc}",
                        failed_stage="全自动 Agent",
                    )
                )
    with action_cols[2]:
        st.caption("新增行请留空 ID；保存后系统会自动分配 route_/draft_ ID。勾选删除只删除拆分项，不删除历史报告或已沉淀资产。")


def _render_auto_agent_tab(*, initial_url: str, instruction: str, provider: str, model: str) -> None:
    st.subheader("全自动 Agent")
    if st.session_state.get("platform_writeback_enabled", False):
        platform_case_id = str(st.session_state.get("platform_writeback_case_id") or "").strip()
        platform_scenario_id = str(st.session_state.get("platform_scenario_id") or "").strip()
        if platform_case_id:
            st.info(f"生成源码将同步到已有平台用例：{platform_case_id}")
        elif platform_scenario_id:
            st.info(f"将在平台场景 {platform_scenario_id} 下创建 UI 用例并保存源码。")
        elif st.session_state.get("platform_auto_resolve", True):
            st.info("Agent 将根据测试需求自动匹配平台场景，并创建 UI 用例保存源码。")
        else:
            st.warning("平台写入已开启，但尚未选择场景或已有平台用例。")
    start_disabled = not instruction.strip() or not initial_url.strip()
    cols = st.columns([1, 1, 3])
    with cols[0]:
        if st.button("一键全自动运行", type="primary", disabled=start_disabled):
            _start_auto_agent_run(initial_url=initial_url, instruction=instruction, provider=provider, model=model)
            st.rerun()
    with cols[1]:
        if st.button("刷新状态", disabled=not st.session_state.get("auto_agent_job_id")):
            _refresh_auto_agent_state()
            st.rerun()
    with cols[2]:
        if st.session_state.get("auto_agent_job_id"):
            st.caption(f"任务 ID：{st.session_state.auto_agent_job_id}")

    payload = _refresh_auto_agent_state(apply_completed_case=True)
    if st.session_state.auto_agent_error:
        st.warning(_format_agent_failure(st.session_state.auto_agent_error, failed_stage="全自动 Agent"))
    if not payload:
        st.info("尚未启动全自动 Agent。输入目标 URL 和测试目标后点击一键运行。")
        matches = match_route_assets(initial_url, instruction, limit=3) if instruction.strip() else []
        if matches:
            with st.expander("当前目标可能复用的全局节点", expanded=False):
                for match in matches:
                    st.write(f"- {match.asset.asset_id} | {match.asset.title} | score={match.score:.2f} | {match.reason}")
        return

    status = str(payload.get("status") or "")
    current_stage = str(payload.get("current_stage") or "")
    progress = float(payload.get("progress") or 0.0)
    metric_cols = st.columns(4)
    metric_cols[0].metric("状态", _auto_status_with_verdict(payload))
    metric_cols[1].metric("当前阶段", _auto_stage_zh(current_stage))
    metric_cols[2].metric("进度", f"{progress * 100:.0f}%")
    metric_cols[3].metric("用例 ID", str(payload.get("case_id") or st.session_state.get("auto_agent_case_id") or "-"))
    st.progress(min(1.0, max(0.0, progress)))

    _render_auto_suite_breakdown(payload)
    if status == "waiting_approval":
        _render_auto_suite_review_controls(payload)

    events = payload.get("events") or []
    if events:
        with st.expander("执行事件", expanded=True):
            st.dataframe(
                [
                    {
                        "time": item.get("at", ""),
                        "stage": _auto_stage_zh(str(item.get("stage", ""))),
                        "level": _auto_level_zh(str(item.get("level", ""))),
                        "message": _auto_event_message_zh(str(item.get("message", ""))),
                    }
                    for item in events[-30:]
                ],
                hide_index=True,
                width="stretch",
            )

    result = payload.get("result") or {}
    items = result.get("items") or []
    if result:
        failed_stage = str(result.get("failed_stage") or "")
        failed_item_kind = str(result.get("failed_item_kind") or "")
        failed_item_id = str(result.get("failed_item_id") or "")
        failure_reason = str(result.get("failure_reason") or result.get("pipeline_failure_context") or "")
        if not (failed_stage or failed_item_id or failure_reason):
            failed_item = next(
                (
                    item
                    for item in items
                    if item.get("failed_stage") or item.get("failure_reason") or item.get("final_success") is False
                ),
                {},
            )
            failed_stage = str(failed_item.get("failed_stage") or ("Runner" if failed_item.get("final_success") is False else ""))
            failed_item_kind = str(failed_item.get("kind") or "")
            failed_item_id = str(failed_item.get("item_id") or failed_item.get("case_id") or "")
            failure_reason = str(
                failed_item.get("failure_reason")
                or failed_item.get("runner_summary")
                or failed_item.get("generator_error")
                or ""
            )
        if failed_stage or failed_item_id or failure_reason:
            failed_item = " ".join(
                part for part in [failed_item_kind, failed_item_id] if part
            )
            st.error(
                f"失败定位：{failed_stage or '-'}"
                f"{f' / {failed_item}' if failed_item else ''}。"
                f"原因：{_format_agent_failure(failure_reason, failed_stage=failed_stage or 'Agent')}"
            )
        pipeline_contract_gaps = list(result.get("pipeline_contract_gaps") or [])
        if pipeline_contract_gaps:
            st.warning(
                _format_agent_failure(
                    "完整性门禁发现最终流程遗漏了业务步骤，系统已阻止 Runner 结果被误报为通过。",
                    failed_stage="Generator",
                    failure_category="case_definition_validation_failed",
                )
            )
            contract_rows: list[dict[str, str]] = []
            for gap in pipeline_contract_gaps:
                missing = []
                for group in list(gap.get("missing") or []):
                    alternatives = [str(value) for value in list(group.get("alternatives") or []) if str(value).strip()]
                    if alternatives:
                        missing.append(" / ".join(alternatives))
                contract_rows.append(
                    {
                        "类型": _auto_item_kind_zh(str(gap.get("item_kind") or "")),
                        "执行项": str(gap.get("item_id") or ""),
                        "遗漏动作或结果": "；".join(missing),
                    }
                )
            st.dataframe(contract_rows, hide_index=True, width="stretch")
        contract_recovery_attempts = list(result.get("pipeline_contract_recovery_attempts") or [])
        if contract_recovery_attempts:
            passed_attempts = sum(
                1 for attempt in contract_recovery_attempts if int(attempt.get("missing_item_count_after") or 0) == 0
            )
            st.caption(
                f"完整流程自动重建：{len(contract_recovery_attempts)} 次；"
                f"完整候选：{passed_attempts} 次。"
            )
        execution_mode = str(result.get("execution_mode") or "")
        if execution_mode == "suite_pipeline":
            st.caption("执行模式：套件流水线（先复用/生成增量节点，最后 Runner 执行一次累计 Playwright 流程）")
        elif execution_mode:
            st.caption(f"执行模式：{execution_mode}")
        asset_library_path = str(result.get("asset_library_path") or (payload.get("artifact_refs") or {}).get("asset_library_path") or "")
        pipeline_chain_path = str(result.get("pipeline_chain_path") or (payload.get("artifact_refs") or {}).get("pipeline_chain_path") or "")
        if asset_library_path:
            st.caption(f"Asset library index: {asset_library_path}")
        if pipeline_chain_path:
            st.caption(f"Pipeline chain artifact: {pipeline_chain_path}")
    if items:
        st.markdown("#### 自动执行项")
        st.dataframe(
            [
                {
                    "类型": _auto_item_kind_zh(str(item.get("kind", ""))),
                    "执行项": item.get("item_id") or item.get("case_id", ""),
                    "执行路径": _auto_execution_path_zh(str(item.get("execution_path", ""))),
                    "复用角色": item.get("reuse_role", ""),
                    "复用节点": " -> ".join(item.get("route_asset_ids") or []),
                    "最近父节点": item.get("nearest_parent_asset_id", ""),
                    "覆盖评分": item.get("coverage_score", 0),
                    "最终结论": _auto_item_final_label(item),
                    "Planner恢复": "已启用" if item.get("planner_recovery_used") else "",
                    "失败阶段": item.get("failed_stage", ""),
                    "失败原因": redact_sensitive_text(str(item.get("failure_reason") or item.get("blocked_reason") or ""))[:220],
                    "Healer": _auto_item_healer_label(item),
                    "报告": item.get("report_path", ""),
                }
                for item in items
            ],
            hide_index=True,
            width="stretch",
        )

    if status in {"completed", "failed"} and st.session_state.get("auto_agent_job_id"):
        try:
            report = get_default_service().get_run_report(job_id=st.session_state.auto_agent_job_id)
            if report.report_markdown:
                st.markdown("#### 总报告")
                st.markdown(redact_sensitive_text(report.report_markdown))
                if report.report_path:
                    st.caption(f"报告文件：{report.report_path}")
        except Exception as exc:
            st.warning(
                _format_agent_failure(
                    f"无法读取全自动总报告：{type(exc).__name__}: {exc}",
                    failed_stage="全自动 Agent",
                )
            )

    if status in {"queued", "running"} and st.session_state.get("auto_agent_auto_refresh"):
        time.sleep(1.0)
        st.rerun()


def _recent_runner_runs(*, initial_url: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
    if not RUNS_DIR.exists():
        return []
    target_url = normalize_url(initial_url)
    runs: list[dict[str, Any]] = []
    for metadata_path in RUNS_DIR.glob("*/metadata.json"):
        metadata = _read_json_file(metadata_path)
        if metadata.get("stage") != "runner":
            continue
        if target_url and normalize_url(str(metadata.get("target_url") or "")) != target_url:
            continue
        run_dir = metadata_path.parent
        result = _read_json_file(run_dir / "result.json")
        runs.append(
            {
                "run_id": metadata.get("run_id") or run_dir.name,
                "run_dir": str(run_dir),
                "created_at": metadata.get("created_at") or "",
                "case_id": metadata.get("case_id") or "",
                "success": result.get("success", metadata.get("success")),
                "summary": result.get("summary") or result.get("error") or "",
                "instruction": metadata.get("instruction") or "",
                "report_path": str(run_dir / "report.md"),
            }
        )
    runs.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return runs[:limit]


def _runner_run_rows(runs: list[dict[str, Any]]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for run in runs:
        success = run.get("success")
        status = "PASS" if success is True else "FAIL" if success is False else "未知"
        rows.append(
            {
                "运行时间": run.get("created_at") or "",
                "状态": status,
                "用例 ID": run.get("case_id") or "",
                "摘要": redact_sensitive_text(str(run.get("summary") or ""))[:160],
                "需求": redact_sensitive_text(str(run.get("instruction") or ""))[:220],
                "报告文件": run.get("report_path") or "",
                "运行目录": run.get("run_dir") or "",
            }
        )
    return rows


def _render_recent_runner_reports(*, initial_url: str) -> None:
    with st.expander("最近 Runner 报告", expanded=bool(st.session_state.runner_success is None)):
        same_url_only = st.checkbox("只看当前 URL", value=True, key="recent_runner_same_url_only")
        runs = _recent_runner_runs(initial_url=initial_url if same_url_only else None, limit=40)
        if not runs:
            st.caption("还没有可查询的 Runner 报告。运行 Runner 后会自动出现在这里。")
            return
        st.dataframe(_runner_run_rows(runs), hide_index=True, width="stretch", height=220)
        selected_run_id = st.selectbox(
            "选择要查看的报告",
            options=[str(run["run_id"]) for run in runs],
            format_func=lambda run_id: next(
                (
                    f"{run.get('created_at') or ''} | "
                    f"{'PASS' if run.get('success') is True else 'FAIL' if run.get('success') is False else '未知'} | "
                    f"{run.get('case_id') or '-'}"
                    for run in runs
                    if str(run.get("run_id")) == run_id
                ),
                run_id,
            ),
            key="recent_runner_report_select",
        )
        selected = next((run for run in runs if str(run.get("run_id")) == selected_run_id), runs[0])
        preview_report_path = Path(str(selected.get("report_path") or ""))
        if preview_report_path.is_file():
            with st.expander("报告预览", expanded=False):
                st.markdown(redact_sensitive_text(_strip_markdown_image_lines(preview_report_path.read_text(encoding="utf-8", errors="replace"))))
        if st.button("加载这个 Runner 报告到当前面板", key="load_recent_runner_report"):
            if _load_runner_run_dir_into_state(str(selected.get("run_dir") or "")):
                st.session_state.case_notice = f"已加载 Runner 报告：{selected.get('run_dir')}。"
                st.rerun()
            st.warning(_format_agent_failure("加载失败：没有找到该 Runner 产物。", failed_stage="Runner"))


def _suite_from_state() -> TestSuiteDraft | None:
    payload = st.session_state.get("architect_suite_payload") or {}
    if not isinstance(payload, dict) or not payload:
        return None
    try:
        return assign_draft_ids(TestSuiteDraft.model_validate(payload))
    except ValueError:
        return None


def _store_architect_suite(suite: TestSuiteDraft) -> None:
    suite = assign_draft_ids(suite)
    st.session_state.architect_suite_payload = suite.model_dump()
    st.session_state.architect_suite_id = suite.suite_id
    if suite.drafts and not st.session_state.get("architect_selected_draft_id"):
        st.session_state.architect_selected_draft_id = suite.drafts[0].draft_id
    if suite.route_fragments and not st.session_state.get("architect_selected_route_id"):
        st.session_state.architect_selected_route_id = suite.route_fragments[0].route_id


def _draft_risk_label(value: str) -> str:
    return DRAFT_RISK_LABELS.get(value, value or "-")


def _draft_status_label(value: str) -> str:
    return DRAFT_STATUS_LABELS.get(value, value or "-")


def _artifact_status_label(status: str, *, has_plan: bool, has_dsl: bool, has_code: bool) -> str:
    if status in {"failed", "error"}:
        return "失败"
    if status in {"generated", "generated_code"}:
        if has_code:
            return "已生成代码"
        if has_dsl:
            return "已有 DSL，待生成代码"
        if has_plan:
            return "已有计划，待生成 DSL/代码"
        return "生成未完成"
    if status == "planned" and not has_plan:
        return "计划未保存"
    return _draft_status_label(status)


def _replace_draft_in_suite(suite: TestSuiteDraft, updated_draft: TestCaseDraft) -> TestSuiteDraft:
    return suite.model_copy(
        update={
            "drafts": [
                updated_draft if draft.draft_id == updated_draft.draft_id else draft
                for draft in suite.drafts
            ]
        }
    )


def _delete_draft_from_suite(
    *,
    suite: TestSuiteDraft,
    draft_id: str,
    provider: str,
    model: str,
) -> TestSuiteDraft:
    return _delete_drafts_from_suite(
        suite=suite,
        draft_ids=[draft_id],
        provider=provider,
        model=model,
    )


def _delete_drafts_from_suite(
    *,
    suite: TestSuiteDraft,
    draft_ids: list[str],
    provider: str,
    model: str,
) -> TestSuiteDraft:
    delete_ids = {draft_id for draft_id in draft_ids if draft_id}
    if not delete_ids:
        return suite
    remaining_drafts: list[TestCaseDraft] = []
    for draft in suite.drafts:
        if draft.draft_id in delete_ids:
            continue
        if any(draft_id in draft.depends_on_drafts for draft_id in delete_ids):
            remaining_drafts.append(
                draft.model_copy(
                    update={
                        "depends_on_drafts": [
                            dependency_id
                            for dependency_id in draft.depends_on_drafts
                            if dependency_id not in delete_ids
                        ],
                        "status": "draft" if draft.status in {"approved", "queued", "loaded"} else draft.status,
                    }
                )
            )
        else:
            remaining_drafts.append(draft)

    saved = save_suite_draft(
        suite.model_copy(update={"drafts": remaining_drafts}),
        llm_provider=provider,
        llm_model=model,
    )
    _store_architect_suite(saved)
    if st.session_state.get("active_architect_draft_id") in delete_ids:
        _clear_active_architect_draft_link()
    next_draft_id = remaining_drafts[0].draft_id if remaining_drafts else ""
    st.session_state.pending_architect_selected_draft_id = next_draft_id
    return saved


def _add_manual_draft_to_suite(
    *,
    suite: TestSuiteDraft,
    title: str,
    instruction: str,
    priority: str,
    risk_level: str,
    automatable: bool,
    depends_on_route: str,
    depends_on_drafts: list[str],
    success_criteria: list[str],
    provider: str,
    model: str,
) -> tuple[TestSuiteDraft, str]:
    cleaned_title = title.strip()
    cleaned_instruction = instruction.strip()
    if not cleaned_title:
        raise ValueError("新增草案需要填写草案标题。")
    if not cleaned_instruction:
        raise ValueError("新增草案需要填写发送给 Planner 的单用例需求。")

    new_draft = TestCaseDraft(
        title=cleaned_title,
        instruction=cleaned_instruction,
        priority=priority,
        risk_level=risk_level,
        automatable=automatable,
        requires_human_confirmation=risk_level != "readonly",
        depends_on_route=depends_on_route.strip(),
        depends_on_drafts=depends_on_drafts,
        success_criteria=success_criteria or ["完成目标中的可见结果验证。"],
        status="draft",
    )
    saved = save_suite_draft(
        suite.model_copy(update={"drafts": [*suite.drafts, new_draft]}),
        llm_provider=provider,
        llm_model=model,
    )
    _store_architect_suite(saved)
    new_draft_id = saved.drafts[-1].draft_id if saved.drafts else ""
    st.session_state.pending_architect_selected_draft_id = new_draft_id
    return saved, new_draft_id


def _replace_route_in_suite(suite: TestSuiteDraft, updated_route: RouteFragment) -> TestSuiteDraft:
    return suite.model_copy(
        update={
            "route_fragments": [
                updated_route if route.route_id == updated_route.route_id else route
                for route in suite.route_fragments
            ]
        }
    )


def _route_and_descendant_ids(suite: TestSuiteDraft, route_id: str) -> set[str]:
    affected = {route_id} if route_id else set()
    changed = True
    while changed:
        changed = False
        for route in suite.route_fragments:
            if route.route_id and route.depends_on_route in affected and route.route_id not in affected:
                affected.add(route.route_id)
                changed = True
    return affected


def _clear_route_artifacts(route: RouteFragment) -> RouteFragment:
    return route.model_copy(
        update={
            "status": "draft",
            "plan_markdown": "",
            "action_dsl": "",
            "generated_code": "",
            "storage_state": "",
            "runner_run_dir": "",
            "last_error": "",
        }
    )


def _clear_draft_route_coverage(draft: TestCaseDraft) -> TestCaseDraft:
    return draft.model_copy(
        update={
            "status": "draft",
            "covered_by_route": "",
            "runner_run_dir": "",
            "last_error": "",
        }
    )


def _route_by_id(suite: TestSuiteDraft | None, route_id: str) -> RouteFragment | None:
    if not suite or not route_id:
        return None
    return next((route for route in suite.route_fragments if route.route_id == route_id), None)


def _route_chain_for_id(suite: TestSuiteDraft | None, route_id: str) -> list[RouteFragment]:
    if not suite or not route_id:
        return []
    routes: list[RouteFragment] = []
    seen: set[str] = set()
    current_id = route_id
    while current_id and current_id not in seen:
        seen.add(current_id)
        route = _route_by_id(suite, current_id)
        if not route:
            break
        routes.append(route)
        current_id = route.depends_on_route
    return list(reversed(routes))


def _draft_by_id(suite: TestSuiteDraft | None, draft_id: str) -> TestCaseDraft | None:
    if not suite or not draft_id:
        return None
    return next((draft for draft in suite.drafts if draft.draft_id == draft_id), None)


def _draft_dependency_chain_for_draft(suite: TestSuiteDraft | None, draft: TestCaseDraft | None) -> list[TestCaseDraft]:
    if not suite or not draft:
        return []

    ordered: list[TestCaseDraft] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(draft_id: str) -> None:
        if not draft_id or draft_id in visited or draft_id in visiting:
            return
        visiting.add(draft_id)
        dependency = _draft_by_id(suite, draft_id)
        if dependency:
            for parent_id in dependency.depends_on_drafts:
                visit(parent_id)
            ordered.append(dependency)
        visiting.remove(draft_id)
        visited.add(draft_id)

    for dependency_id in draft.depends_on_drafts:
        visit(dependency_id)
    return ordered


def _draft_dependency_chain_label(drafts: list[TestCaseDraft]) -> str:
    return " -> ".join(draft.draft_id for draft in drafts if draft.draft_id)


def _draft_dependency_done(draft: TestCaseDraft) -> bool:
    return draft.status in {"runner_passed", *VERIFIED_STATUSES}


def _draft_dependency_block_reason(suite: TestSuiteDraft | None, draft: TestCaseDraft | None) -> str:
    if not suite or not draft:
        return ""
    missing_ids = [draft_id for draft_id in draft.depends_on_drafts if not _draft_by_id(suite, draft_id)]
    if missing_ids:
        return f"用例 {draft.draft_id} 依赖的草案不存在：{', '.join(missing_ids)}。请修正依赖用例。"

    chain = _draft_dependency_chain_for_draft(suite, draft)
    for dependency in chain:
        if not _draft_dependency_done(dependency):
            return (
                f"用例 {draft.draft_id} 依赖前置用例 {dependency.draft_id}（{dependency.title}），"
                f"但该前置用例当前状态是 `{_draft_status_label(dependency.status)}`。请先运行该前置用例并让 Runner PASS。"
            )
    return ""


def _draft_dependencies_context_markdown(suite: TestSuiteDraft | None, draft: TestCaseDraft | None) -> str:
    chain = _draft_dependency_chain_for_draft(suite, draft)
    if not chain:
        return ""
    lines = [
        "用例依赖链（按前置数据/状态顺序）：",
        _draft_dependency_chain_label(chain),
    ]
    for dependency in chain:
        lines.extend(
            [
                "",
                f"### {dependency.draft_id} | {dependency.title}",
                f"- 状态：{_draft_status_label(dependency.status)}",
                f"- 目标：{dependency.instruction}",
            ]
        )
        if dependency.verified_case_id:
            lines.append(f"- 已验证用例：{dependency.verified_case_id}")
        if dependency.runner_run_dir:
            lines.append(f"- 最近 Runner 证据：{dependency.runner_run_dir}")
        if dependency.data_requirements:
            lines.append(f"- 数据要求：{'; '.join(dependency.data_requirements)}")
        if dependency.success_criteria:
            lines.append(f"- 成功标准：{'; '.join(dependency.success_criteria)}")
    return redact_sensitive_text("\n".join(lines))


def _covered_route_for_draft(suite: TestSuiteDraft | None, draft: TestCaseDraft | None) -> RouteFragment | None:
    if not suite or not draft or not draft.covered_by_route:
        return None
    return _route_by_id(suite, draft.covered_by_route)


def _active_route() -> RouteFragment | None:
    suite = _suite_from_state()
    return _route_by_id(suite, st.session_state.get("active_architect_route_id", ""))


def _active_draft_covered_route() -> RouteFragment | None:
    suite = _suite_from_state()
    draft = _draft_by_id(suite, st.session_state.get("active_architect_draft_id", ""))
    return _covered_route_for_draft(suite, draft)


def _route_reusable_action_dsl(route: RouteFragment | None) -> str:
    if not route:
        return ""
    route_code_origin = route.generated_code_origin.strip().lower()
    if (
        route.status in {"runner_passed", *VERIFIED_STATUSES}
        and route.action_dsl.strip()
        and route_code_origin not in {"healer", "manual", "request"}
    ):
        try:
            parse_action_plan_json(route.action_dsl)
            return route.action_dsl
        except ValueError:
            return ""
    asset_dsl = compose_asset_action_dsl(route.depends_on_assets)
    if asset_dsl.strip():
        try:
            parse_action_plan_json(asset_dsl)
            return asset_dsl
        except ValueError:
            return ""
    return ""


def _route_is_reusable(route: RouteFragment | None) -> bool:
    return bool(_route_reusable_action_dsl(route))


def _status_is_done(status: str) -> bool:
    return status in {ROUTE_COVERED_STATUS, "runner_passed", *VERIFIED_STATUSES}


def _route_can_be_approved(route: RouteFragment) -> bool:
    return route.status in {"draft", "failed", "rejected"}


def _route_can_be_loaded(route: RouteFragment) -> bool:
    return route.status in {"approved", "queued", "loaded", "planned", "generated", "failed", "runner_passed", *VERIFIED_STATUSES}


def _route_approval_hint(route: RouteFragment) -> str:
    if _route_can_be_approved(route):
        return "保存无误后先批准路径。"
    if route.status == "draft":
        return "路径仍是草稿，先保存并批准后再加载。"
    return f"当前状态 `{route.status}` 不需要重复批准。"


def _route_load_hint(route: RouteFragment) -> str:
    if _route_can_be_loaded(route):
        return "会把当前选中的路径目标加载到 Planner。"
    if route.status == "draft":
        return "路径还是草稿，先点击“批准路径”。"
    if route.status == "rejected":
        return "路径已拒绝，需先修改并重新批准。"
    return f"当前状态 `{route.status}` 暂不能加载。"


def _active_draft_matches_instruction(instruction: str) -> bool:
    active_instruction = st.session_state.get("active_architect_draft_instruction", "")
    return bool(active_instruction) and normalize_instruction(active_instruction) == normalize_instruction(instruction)


def _active_route_matches_instruction(instruction: str) -> bool:
    active_instruction = st.session_state.get("active_architect_route_instruction", "")
    return bool(active_instruction) and normalize_instruction(active_instruction) == normalize_instruction(instruction)


def _clear_active_architect_draft_link() -> None:
    st.session_state.active_architect_draft_id = ""
    st.session_state.active_architect_draft_instruction = ""
    if not st.session_state.get("active_architect_route_id"):
        st.session_state.active_architect_suite_id = ""
        st.session_state.active_architect_loaded_label = ""


def _clear_active_architect_route_link() -> None:
    st.session_state.active_architect_route_id = ""
    st.session_state.active_architect_route_instruction = ""
    if not st.session_state.get("active_architect_draft_id"):
        st.session_state.active_architect_suite_id = ""
        st.session_state.active_architect_loaded_label = ""


def _clear_active_architect_links() -> None:
    _clear_active_architect_draft_link()
    _clear_active_architect_route_link()


def _mark_architect_draft_status(
    *,
    suite_id: str,
    draft_id: str,
    status: str,
    verified_case_id: str = "",
    runner_run_dir: str = "",
    last_error: str = "",
) -> TestSuiteDraft | None:
    if not suite_id or not draft_id:
        return None
    saved = update_draft_status(
        suite_id=suite_id,
        draft_id=draft_id,
        status=status,
        verified_case_id=verified_case_id,
        runner_run_dir=runner_run_dir,
        last_error=last_error,
    )
    if saved and st.session_state.get("architect_suite_id") == saved.suite_id:
        _store_architect_suite(saved)
    return saved


def _mark_architect_route_status(
    *,
    suite_id: str,
    route_id: str,
    status: str,
    plan_markdown: str | None = None,
    action_dsl: str | None = None,
    generated_code: str | None = None,
    runner_run_dir: str = "",
    last_error: str = "",
) -> TestSuiteDraft | None:
    if not suite_id or not route_id:
        return None
    saved = update_route_fragment(
        suite_id=suite_id,
        route_id=route_id,
        status=status,
        plan_markdown=plan_markdown,
        action_dsl=action_dsl,
        generated_code=generated_code,
        runner_run_dir=runner_run_dir,
        last_error=last_error,
    )
    if saved and st.session_state.get("architect_suite_id") == saved.suite_id:
        _store_architect_suite(saved)
    if saved and status in {"runner_passed", *VERIFIED_STATUSES}:
        updated_route = _route_by_id(saved, route_id)
        if updated_route:
            try:
                promoted = promote_route_fragment_to_asset(saved, updated_route, initial_url=saved.initial_url)
                if promoted:
                    st.session_state.route_asset_notice = f"已将共享路径 {route_id} 沉淀为全局节点资产 {promoted.asset_id}。"
            except (OSError, ValueError) as exc:
                st.session_state.route_asset_notice = f"共享路径已通过，但沉淀为全局节点资产失败：{exc}"
    return saved


def _mark_active_architect_draft_status(
    status: str,
    *,
    instruction: str,
    verified_case_id: str = "",
    runner_run_dir: str = "",
    last_error: str = "",
) -> TestSuiteDraft | None:
    if not _active_draft_matches_instruction(instruction):
        return None
    return _mark_architect_draft_status(
        suite_id=st.session_state.get("active_architect_suite_id", ""),
        draft_id=st.session_state.get("active_architect_draft_id", ""),
        status=status,
        verified_case_id=verified_case_id,
        runner_run_dir=runner_run_dir,
        last_error=last_error,
    )


def _mark_active_architect_route_status(
    status: str,
    *,
    instruction: str,
    plan_markdown: str | None = None,
    action_dsl: str | None = None,
    generated_code: str | None = None,
    runner_run_dir: str = "",
    last_error: str = "",
) -> TestSuiteDraft | None:
    if not _active_route_matches_instruction(instruction):
        return None
    return _mark_architect_route_status(
        suite_id=st.session_state.get("active_architect_suite_id", ""),
        route_id=st.session_state.get("active_architect_route_id", ""),
        status=status,
        plan_markdown=plan_markdown,
        action_dsl=action_dsl,
        generated_code=generated_code,
        runner_run_dir=runner_run_dir,
        last_error=last_error,
    )


def _apply_route_artifacts_to_current_work(route: RouteFragment) -> list[str]:
    loaded: list[str] = []
    route_plan_markdown = route.plan_markdown or _asset_chain_plan_markdown(route.depends_on_assets)
    if route_plan_markdown:
        _set_editor_value("plan_text", "plan_text_editor", route_plan_markdown)
        st.session_state.plan_approved = True
        st.session_state.approved_plan_snapshot = route_plan_markdown
        loaded.append("Planner 计划")
    route_reusable_action_dsl = _route_reusable_action_dsl(route)
    if route_reusable_action_dsl:
        st.session_state.generator_action_dsl = route_reusable_action_dsl
        loaded.append("Action DSL")
    if route.generated_code:
        _set_editor_value(
            "generated_code",
            "generated_code_editor",
            normalize_generated_code_for_runner(route.generated_code),
        )
        loaded.append("Generator 代码")
    if loaded:
        _clear_current_runner_result()
        st.session_state.generator_error = ""
        st.session_state.code_promotion_notice = ""
    return loaded


def _asset_ids_from_match_notes(notes: list[str]) -> list[str]:
    asset_ids: list[str] = []
    seen: set[str] = set()
    for note in notes:
        match = re.search(r"\basset_[0-9a-f]{12}\b", note)
        if not match:
            continue
        asset_id = match.group(0)
        if asset_id not in seen:
            seen.add(asset_id)
            asset_ids.append(asset_id)
    return asset_ids


def _asset_chain_has_action_dsl(asset_ids: list[str]) -> bool:
    action_dsl = compose_asset_action_dsl(asset_ids)
    if not action_dsl.strip():
        return False
    try:
        parse_action_plan_json(action_dsl)
    except ValueError:
        return False
    return True


def _asset_chain_plan_markdown(asset_ids: list[str]) -> str:
    return compose_asset_plan_markdown(asset_ids)


def _has_route_asset_checkpoint_skip_guard(code: str) -> bool:
    return "routeAssetCheckpointReady" in code


def _render_asset_chain_code(*, asset_ids: list[str], instruction: str, initial_url: str) -> str:
    try:
        return render_asset_generated_code(asset_ids, instruction=instruction, initial_url=initial_url)
    except Exception as exc:
        st.session_state.generator_error = f"Failed to render reused route asset code: {type(exc).__name__}: {exc}"
        return ""


def _apply_route_asset_artifacts_to_current_work(
    asset_ids: list[str],
    *,
    instruction: str,
    initial_url: str,
    full_coverage: bool,
    fill_missing_only: bool = False,
) -> list[str]:
    assets = expand_route_asset_chain(asset_ids)
    if not assets:
        return []

    loaded: list[str] = []
    action_dsl = compose_asset_action_dsl(asset_ids)
    plan_markdown = _asset_chain_plan_markdown(asset_ids)
    needs_plan = not fill_missing_only or not st.session_state.plan_text.strip()
    needs_dsl = not fill_missing_only or not st.session_state.generator_action_dsl.strip()
    stale_checkpoint_skip = _has_route_asset_checkpoint_skip_guard(st.session_state.generated_code)
    needs_code = not fill_missing_only or not st.session_state.generated_code.strip() or stale_checkpoint_skip
    if plan_markdown and needs_plan:
        _set_editor_value("plan_text", "plan_text_editor", plan_markdown)
        st.session_state.plan_approved = True
        st.session_state.approved_plan_snapshot = plan_markdown
        loaded.append("Planner plan")
    elif (
        plan_markdown
        and st.session_state.plan_text.strip() == plan_markdown.strip()
        and not st.session_state.plan_approved
    ):
        st.session_state.plan_approved = True
        st.session_state.approved_plan_snapshot = st.session_state.plan_text
        loaded.append("Planner approval")
    if action_dsl and needs_dsl:
        st.session_state.generator_action_dsl = action_dsl
        loaded.append("Action DSL")
    if needs_code:
        rendered_code = _render_asset_chain_code(
            asset_ids=asset_ids,
            instruction=instruction,
            initial_url=initial_url,
        )
        if rendered_code:
            _set_editor_value("generated_code", "generated_code_editor", normalize_generated_code_for_runner(rendered_code))
            loaded.append("Generator code")
        elif assets[-1].generated_code.strip() and not _has_route_asset_checkpoint_skip_guard(assets[-1].generated_code):
            _set_editor_value(
                "generated_code",
                "generated_code_editor",
                normalize_generated_code_for_runner(assets[-1].generated_code),
            )
            loaded.append("Generator code")
        elif assets[-1].generated_code.strip():
            st.session_state.generator_error = (
                "Stored route asset code contains an obsolete checkpoint-skip guard. "
                "Regenerate this asset from Action DSL or rerun Generator before Runner."
            )
    if loaded:
        _clear_current_runner_result()
        st.session_state.generator_error = ""
        if "Generator code" in loaded:
            st.session_state.code_promotion_notice = (
                "Loaded reusable route asset plan/code into Planner/Generator. Runner will still execute the full Playwright code from the start."
            )
        else:
            st.session_state.code_promotion_notice = (
                "Loaded verified global route asset plan/DSL. Generator still needs to render code before Runner."
            )
    return loaded


def _ensure_active_route_asset_artifacts_loaded(*, instruction: str, initial_url: str) -> list[str]:
    return []

    # Legacy Agent-owned asset loading is intentionally unreachable.
    asset_ids = _active_route_asset_ids()
    if not asset_ids:
        return []
    missing_artifacts = (
        not st.session_state.plan_text.strip()
        or not st.session_state.generator_action_dsl.strip()
        or not st.session_state.generated_code.strip()
        or _has_route_asset_checkpoint_skip_guard(st.session_state.generated_code)
        or not st.session_state.plan_approved
    )
    if not missing_artifacts:
        return []
    loaded = _apply_route_asset_artifacts_to_current_work(
        asset_ids,
        instruction=instruction,
        initial_url=initial_url,
        full_coverage=False,
        fill_missing_only=True,
    )
    if loaded:
        st.session_state.route_asset_notice = (
            f"已自动加载当前全局节点流程产物：{_route_asset_chain_label(asset_ids)}。"
            "Planner/Generator/Runner 现在共享同一份复用产物。"
        )
    return loaded


def _load_architect_draft_into_current_goal(suite: TestSuiteDraft, draft: TestCaseDraft) -> TestSuiteDraft:
    dependency_block_reason = "" if _status_is_done(draft.status) else _draft_dependency_block_reason(suite, draft)
    if dependency_block_reason:
        st.session_state.architect_error = dependency_block_reason
        return suite

    saved = suite
    if draft.status in {"draft", "approved", "queued"}:
        saved = _mark_architect_draft_status(
            suite_id=suite.suite_id,
            draft_id=draft.draft_id,
            status="loaded",
        ) or suite
    updated_draft = next((item for item in saved.drafts if item.draft_id == draft.draft_id), draft)
    covered_route = _covered_route_for_draft(saved, updated_draft)
    st.session_state.active_architect_suite_id = saved.suite_id
    st.session_state.active_architect_draft_id = updated_draft.draft_id
    st.session_state.active_architect_draft_instruction = updated_draft.instruction
    st.session_state.active_architect_route_id = ""
    st.session_state.active_architect_route_instruction = ""
    st.session_state.active_architect_loaded_label = f"Case draft: {updated_draft.draft_id} | {updated_draft.title}"
    st.session_state.active_case_instruction = updated_draft.instruction
    st.session_state.pending_instruction_editor_value = updated_draft.instruction
    st.session_state.pending_architect_selected_draft_id = updated_draft.draft_id
    auto_asset_ids = route_asset_ids_for_draft(saved, updated_draft)
    asset_loaded: list[str] = []
    if auto_asset_ids:
        st.session_state.route_asset_pending_flow_editor = "\n".join(auto_asset_ids)
        if _reuse_strategy() == "none":
            _set_reuse_strategy("auto")
        direct_asset_ids = _asset_ids_from_match_notes(updated_draft.route_asset_match_notes)
        if direct_asset_ids:
            asset_loaded = _apply_route_asset_artifacts_to_current_work(
                direct_asset_ids,
                instruction=updated_draft.instruction,
                initial_url=saved.initial_url or "",
                full_coverage=True,
            )
        else:
            asset_loaded = _apply_route_asset_artifacts_to_current_work(
                auto_asset_ids,
                instruction=updated_draft.instruction,
                initial_url=saved.initial_url or "",
                full_coverage=False,
            )
    loaded_assets = asset_loaded or (_apply_route_artifacts_to_current_work(covered_route) if covered_route else [])
    if loaded_assets:
        coverage_label = f"route {covered_route.route_id}" if covered_route else f"global assets {_route_asset_chain_label(auto_asset_ids)}"
        st.session_state.architect_notice = (
            f"已加载草案 {updated_draft.draft_id}，状态保持为 `{_draft_status_label(updated_draft.status)}`。"
            f"Loaded reusable artifacts from {coverage_label}: {', '.join(loaded_assets)}."
        )
        return saved
    if auto_asset_ids:
        st.session_state.architect_notice = (
            f"Loaded draft {updated_draft.draft_id}. Reused global route assets as setup: "
            f"{_route_asset_chain_label(auto_asset_ids)}. Case-specific Planner/Generator output is still empty until generated."
        )
        return saved
    st.session_state.architect_notice = (
        f"加载草案 {updated_draft.draft_id} 到目标需求中。然后检查并且运行Runner。"
    )
    return saved


def _load_architect_route_into_current_goal(suite: TestSuiteDraft, route: RouteFragment) -> TestSuiteDraft:
    saved = suite
    latest_route = _route_by_id(saved, route.route_id) or route
    if latest_route.status in {"draft", "approved", "queued"}:
        saved = _mark_architect_route_status(
            suite_id=suite.suite_id,
            route_id=latest_route.route_id,
            status="loaded",
        ) or suite
    updated_route = _route_by_id(saved, latest_route.route_id) or latest_route
    _clear_case_assets_from_state()
    st.session_state.active_architect_suite_id = saved.suite_id
    st.session_state.active_architect_route_id = updated_route.route_id
    st.session_state.active_architect_route_instruction = updated_route.instruction
    st.session_state.active_architect_draft_id = ""
    st.session_state.active_architect_draft_instruction = ""
    st.session_state.active_architect_loaded_label = f"共享路径：{updated_route.route_id} | {updated_route.title}"
    st.session_state.active_case_instruction = updated_route.instruction
    st.session_state.pending_instruction_editor_value = updated_route.instruction
    st.session_state.pending_architect_selected_route_id = updated_route.route_id
    auto_asset_ids = route_asset_ids_for_route(saved, updated_route.route_id)
    if auto_asset_ids:
        st.session_state.route_asset_pending_flow_editor = "\n".join(auto_asset_ids)
        if _reuse_strategy() == "none":
            _set_reuse_strategy("auto")
        direct_asset_ids = list(updated_route.depends_on_assets)
        _apply_route_asset_artifacts_to_current_work(
            direct_asset_ids or auto_asset_ids,
            instruction=updated_route.instruction,
            initial_url=saved.initial_url or "",
            full_coverage=bool(direct_asset_ids),
        )
    if updated_route.plan_markdown:
        st.session_state.plan_text = updated_route.plan_markdown
        st.session_state._sync_plan_editor = True
    if updated_route.action_dsl:
        st.session_state.generator_action_dsl = updated_route.action_dsl
    if updated_route.generated_code:
        st.session_state.generated_code = normalize_generated_code_for_runner(updated_route.generated_code)
        st.session_state._sync_generated_code_editor = True
    st.session_state.architect_notice = f"已将共享路径 {updated_route.route_id} 加载为当前测试目标。"
    return saved


def _suite_progress_counts(suite: TestSuiteDraft) -> dict[str, int]:
    total = len(suite.drafts)
    approved = sum(1 for draft in suite.drafts if draft.status in APPROVED_OR_LATER_STATUSES)
    runner_passed = sum(1 for draft in suite.drafts if draft.status in {"runner_passed", *VERIFIED_STATUSES})
    route_covered = sum(1 for draft in suite.drafts if draft.status == ROUTE_COVERED_STATUS)
    verified = sum(1 for draft in suite.drafts if draft.status in VERIFIED_STATUSES)
    failed = sum(1 for draft in suite.drafts if draft.status == "failed")
    rejected = sum(1 for draft in suite.drafts if draft.status == "rejected")
    active_drafts = [
        draft
        for draft in suite.drafts
        if draft.status != "rejected" and draft.automatable and draft.risk_level != "blocked"
    ]
    active_done = sum(
        1
        for draft in active_drafts
        if draft.status in {ROUTE_COVERED_STATUS, "runner_passed", *VERIFIED_STATUSES}
    )
    active_failed = sum(1 for draft in active_drafts if draft.status == "failed")
    remaining = max(len(active_drafts) - active_done - active_failed, 0)
    return {
        "total": total,
        "approved": approved,
        "runner_passed": runner_passed,
        "route_covered": route_covered,
        "verified": verified,
        "failed": failed,
        "rejected": rejected,
        "remaining": remaining,
    }


def _next_loadable_draft(suite: TestSuiteDraft) -> TestCaseDraft | None:
    preferred_statuses = ("approved", "queued")
    fallback_statuses = ("draft", "loaded", "planned", "generated", "failed")
    for statuses in (preferred_statuses, fallback_statuses):
        for draft in sorted(suite.drafts, key=lambda item: (item.priority, item.draft_id)):
            if draft.status not in statuses:
                continue
            if not draft.automatable or draft.risk_level == "blocked":
                continue
            if _draft_dependency_block_reason(suite, draft):
                continue
            return draft
    return None


def _route_dependency_block_reason(suite: TestSuiteDraft | None, route: RouteFragment | None) -> str:
    if not suite or not route:
        return ""
    for dependency in _route_chain_for_id(suite, route.depends_on_route):
        dependency_action_dsl = _route_reusable_action_dsl(dependency)
        if not dependency_action_dsl:
            return (
                f"共享路径 {route.route_id} 依赖前置路径 {dependency.route_id}（{dependency.title}），"
                f"但该路径当前状态是 `{dependency.status}`，还没有 Runner PASS 的 Action DSL。"
            )
        try:
            parse_action_plan_json(dependency_action_dsl)
        except ValueError as exc:
            return f"共享路径 {route.route_id} 的前置路径 {dependency.route_id} Action DSL 无法解析：{exc}"
    return ""


def _next_runnable_route(suite: TestSuiteDraft) -> RouteFragment | None:
    runnable_statuses = {"approved", "queued", "loaded", "planned", "generated", "failed"}
    for route in suite.route_fragments:
        if route.status not in runnable_statuses:
            continue
        if _route_is_reusable(route):
            continue
        if _route_dependency_block_reason(suite, route):
            continue
        return route
    return None


def _next_runnable_draft(suite: TestSuiteDraft) -> TestCaseDraft | None:
    runnable_statuses = {"approved", "queued", "loaded", "planned", "generated", "failed"}
    for draft in sorted(suite.drafts, key=lambda item: (item.priority, item.draft_id)):
        if draft.status not in runnable_statuses:
            continue
        if not draft.automatable or draft.risk_level == "blocked":
            continue
        if _draft_dependency_block_reason(suite, draft):
            continue
        if draft.depends_on_route and not _active_draft_setup_action_dsl_for(suite, draft):
            continue
        return draft
    return None


def _active_draft_setup_action_dsl_for(suite: TestSuiteDraft, draft: TestCaseDraft) -> str:
    if not draft.depends_on_route:
        return ""
    return _compose_setup_route_action_dsl(_route_chain_for_id(suite, draft.depends_on_route))


def _suite_has_runnable_work(suite: TestSuiteDraft) -> bool:
    return bool(_next_runnable_route(suite) or _next_runnable_draft(suite))


def _run_current_loaded_pipeline(
    *,
    instruction: str,
    initial_url: str,
    provider: str,
    model: str,
    case_id: str,
) -> bool:
    planner_result = _run_planner(
        instruction=instruction,
        initial_url=initial_url,
        provider=provider,
        model=model,
        browser_headless=st.session_state.planner_headless,
        explorer_enabled=st.session_state.planner_explorer_enabled,
    )
    if planner_result.error or not st.session_state.plan_text.strip():
        return False

    st.session_state.plan_approved = True
    st.session_state.approved_plan_snapshot = st.session_state.plan_text

    generator_result = _run_generator(
        instruction=instruction,
        initial_url=initial_url,
        provider=provider,
        model=model,
        case_id=case_id,
    )
    if generator_result.error or not st.session_state.generated_code.strip():
        return False

    runner_result = _run_runner(
        instruction=instruction,
        initial_url=initial_url,
        provider=provider,
        model=model,
        case_id=case_id,
        browser_headless=st.session_state.runner_headless,
    )
    return bool(runner_result.success)


def _run_suite_queue(
    *,
    suite: TestSuiteDraft,
    initial_url: str,
    provider: str,
    model: str,
) -> list[str]:
    steps: list[str] = []
    max_items = max(1, len(suite.route_fragments) + len(suite.drafts))

    for _ in range(max_items):
        latest_suite = _suite_from_state() or suite
        route = _next_runnable_route(latest_suite)
        if route:
            steps.append(f"运行共享路径 {route.route_id}：{route.title}")
            saved = _load_architect_route_into_current_goal(latest_suite, route)
            latest_route = _route_by_id(saved, route.route_id) or route
            if not _run_current_loaded_pipeline(
                instruction=latest_route.instruction,
                initial_url=initial_url,
                provider=provider,
                model=model,
                case_id=latest_route.route_id,
            ):
                steps.append(f"停止：共享路径 {latest_route.route_id} 未通过。")
                break
            steps.append(f"通过：共享路径 {latest_route.route_id}")
            continue

        draft = _next_runnable_draft(latest_suite)
        if draft:
            steps.append(f"运行草案 {draft.draft_id}：{draft.title}")
            saved = _load_architect_draft_into_current_goal(latest_suite, draft)
            latest_draft = _draft_by_id(saved, draft.draft_id) or draft
            if not _run_current_loaded_pipeline(
                instruction=latest_draft.instruction,
                initial_url=initial_url,
                provider=provider,
                model=model,
                case_id=case_id_for(initial_url, latest_draft.instruction),
            ):
                steps.append(f"停止：草案 {latest_draft.draft_id} 未通过。")
                break
            steps.append(f"通过：草案 {latest_draft.draft_id}")
            continue

        steps.append("没有更多已批准且依赖满足的可运行项。")
        break

    return steps


def _approve_all_safe_drafts(suite: TestSuiteDraft) -> tuple[TestSuiteDraft, int]:
    saved = suite
    count = 0
    max_permission_mode = bool(st.session_state.get("max_permission_mode"))
    for draft in suite.drafts:
        allowed_risk = draft.risk_level != "blocked" if max_permission_mode else draft.risk_level == "readonly"
        if draft.status != "draft" or not draft.automatable or not allowed_risk:
            continue
        maybe_saved = _mark_architect_draft_status(
            suite_id=saved.suite_id,
            draft_id=draft.draft_id,
            status="approved",
        )
        if maybe_saved:
            saved = maybe_saved
            count += 1
    return saved, count


def _render_suite_progress(suite: TestSuiteDraft) -> None:
    counts = _suite_progress_counts(suite)
    metric_cols = st.columns(6)
    metric_cols[0].metric("用例总数", counts["total"])
    metric_cols[1].metric("已允许", counts["approved"])
    metric_cols[2].metric("Runner通过", counts["runner_passed"])
    metric_cols[3].metric("路径覆盖", counts["route_covered"])
    metric_cols[4].metric("已验证", counts["verified"])
    metric_cols[5].metric("失败", counts["failed"])
    if counts["remaining"] == 0 and counts["total"]:
        st.success("所有用例都已验证或解决。")
    else:
        st.info(f"{counts['remaining']} 个用例仍然需要验证或解决。")


def _draft_table_rows(suite: TestSuiteDraft) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for draft in suite.drafts:
        rows.append(
            {
                "优先级": draft.priority,
                "操作风险": _draft_risk_label(draft.risk_level),
                "用例状态": _draft_status_label(draft.status),
                "可进入流水线": draft.automatable,
                "依赖路径": draft.depends_on_route,
                "依赖用例": ", ".join(draft.depends_on_drafts),
                "草案 ID": draft.draft_id,
                "用例标题": draft.title,
                "关联已验证用例": ", ".join(draft.related_verified_case_ids),
                "已验证用例 ID": draft.verified_case_id,
                "Runner 运行目录": draft.runner_run_dir,
                "最近错误": redact_sensitive_text(draft.last_error)[:160],
            }
        )
    for row, draft in zip(rows, suite.drafts):
        asset_ids = route_asset_ids_for_draft(suite, draft)
        asset_dsl_available = _asset_chain_has_action_dsl(asset_ids)
        row["Auto assets"] = ", ".join(asset_ids)
        row["Asset runnable"] = asset_dsl_available
        row["Setup source"] = "global assets" if asset_dsl_available else ("shared route" if draft.depends_on_route else "")
        if draft.status == ROUTE_COVERED_STATUS:
            next_step = "Already covered by shared route"
        elif asset_dsl_available:
            next_step = "Load draft; setup will reuse global assets"
        elif draft.depends_on_route:
            next_step = "Run or repair the shared route dependency"
        elif draft.automatable and draft.risk_level != "blocked":
            next_step = "Load draft and continue Planner/Generator"
        else:
            next_step = "Manual review"
        row["Next step"] = next_step
        row["覆盖路径"] = draft.covered_by_route
    return rows


def _draft_table_editor_rows(suite: TestSuiteDraft) -> list[dict[str, object]]:
    return [{"删除": False, **row} for row in _draft_table_rows(suite)]


def _edited_table_records(value: object) -> list[dict[str, object]]:
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            records = to_dict("records")
        except (TypeError, ValueError):
            records = []
        return [dict(row) for row in records if isinstance(row, dict)]
    if isinstance(value, list):
        return [dict(row) for row in value if isinstance(row, dict)]
    return []


def _route_table_rows(suite: TestSuiteDraft) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for route in suite.route_fragments:
        rows.append(
            {
                "路径 ID": route.route_id,
                "标题": route.title,
                "状态": route.status,
                "依赖路径": route.depends_on_route,
                "起点": route.start,
                "终点": route.end,
                "检查点文本": ", ".join(route.checkpoint.visible_texts),
                "已有计划": bool(route.plan_markdown),
                "已有 DSL": bool(route.action_dsl),
                "Runner 运行目录": route.runner_run_dir,
                "最近错误": redact_sensitive_text(route.last_error)[:160],
            }
        )
    for row, route in zip(rows, suite.route_fragments):
        reusable_action_dsl = _route_reusable_action_dsl(route)
        asset_plan_available = bool(_asset_chain_plan_markdown(route.depends_on_assets).strip())
        asset_code_available = any(asset.generated_code.strip() for asset in expand_route_asset_chain(route.depends_on_assets))
        row["已有计划"] = bool(route.plan_markdown or asset_plan_available)
        row["已有 DSL"] = bool(reusable_action_dsl)
        row["Existing plan"] = bool(route.plan_markdown or asset_plan_available)
        row["Existing DSL"] = bool(reusable_action_dsl)
        row["Existing code"] = bool(route.generated_code.strip() or asset_code_available)
        row["Auto assets"] = ", ".join(route.depends_on_assets)
        row["Asset runnable"] = bool(route.depends_on_assets and reusable_action_dsl)
        if route.action_dsl.strip():
            artifact_source = "route runner pass"
        elif reusable_action_dsl:
            artifact_source = "global assets"
        else:
            artifact_source = ""
        row["Artifact source"] = artifact_source
        if reusable_action_dsl and route.depends_on_assets and not route.action_dsl.strip():
            next_step = "Covered by global assets; load draft or route, no rerun needed"
        elif _route_is_reusable(route):
            next_step = "Reusable; rerun only when updating this route"
        elif route.status in {"approved", "queued", "loaded", "planned", "generated", "failed"}:
            next_step = "Run route once to create reusable DSL"
        else:
            next_step = "Approve route before running"
        row["Next step"] = next_step
    return rows


def _suite_report_path(suite_id: str) -> Path:
    return PROJECT_ROOT / "case_drafts" / suite_id / "suite_report.md"


def _status_summary_label(status: str) -> str:
    if status in {"runner_passed", *VERIFIED_STATUSES, ROUTE_COVERED_STATUS}:
        return "PASS"
    if status == "failed":
        return "FAIL"
    if status == "rejected":
        return "REJECTED"
    return _draft_status_label(status)


def _build_suite_report(suite: TestSuiteDraft, steps: list[str]) -> str:
    counts = _suite_progress_counts(suite)
    failed = [draft for draft in suite.drafts if draft.status == "failed"]
    unfinished = [
        draft
        for draft in suite.drafts
        if draft.automatable and draft.risk_level != "blocked" and not _status_is_done(draft.status) and draft.status != "failed"
    ]
    if failed:
        conclusion = "测试未通过"
    elif not unfinished:
        conclusion = "测试通过"
    else:
        conclusion = "部分完成"

    lines = [
        "# Suite 测试执行总报告",
        "",
        "## 一、执行结论",
        f"- 结论：{conclusion}",
        f"- 套件 ID：{suite.suite_id}",
        f"- 生成时间：{datetime.now().isoformat(timespec='seconds')}",
        f"- 目标地址：{suite.initial_url or '未记录'}",
        f"- 用例总数：{counts['total']}",
        f"- Runner 通过：{counts['runner_passed']}",
        f"- 路径覆盖：{counts['route_covered']}",
        f"- 失败：{counts['failed']}",
        f"- 剩余：{counts['remaining']}",
        "",
        "## 二、共享路径结果",
    ]
    if suite.route_fragments:
        lines.extend(["| 路径 ID | 标题 | 状态 | Runner 报告 |", "|---|---|---|---|"])
        for route in suite.route_fragments:
            report = f"{route.runner_run_dir}/report.md" if route.runner_run_dir else ""
            lines.append(
                f"| `{route.route_id}` | {redact_sensitive_text(route.title)} | {_status_summary_label(route.status)} | {report} |"
            )
    else:
        lines.append("无共享路径。")

    lines.extend(["", "## 三、用例草案结果"])
    if suite.drafts:
        lines.extend(["| 草案 ID | 标题 | 状态 | 依赖 | Runner 报告 |", "|---|---|---|---|---|"])
        for draft in suite.drafts:
            dependencies = ", ".join([item for item in [draft.depends_on_route, *draft.depends_on_drafts] if item])
            report = f"{draft.runner_run_dir}/report.md" if draft.runner_run_dir else ""
            lines.append(
                f"| `{draft.draft_id}` | {redact_sensitive_text(draft.title)} | {_status_summary_label(draft.status)} | {dependencies or '-'} | {report} |"
            )
    else:
        lines.append("无草案。")

    if failed:
        lines.extend(["", "## 四、失败项"])
        for draft in failed:
            lines.append(f"- `{draft.draft_id}` {redact_sensitive_text(draft.title)}：{redact_sensitive_text(draft.last_error or '未记录失败原因')}")

    if steps:
        lines.extend(["", "## 五、Suite Runner 步骤"])
        lines.extend(f"{index}. {redact_sensitive_text(step)}" for index, step in enumerate(steps, start=1))

    return "\n".join(lines).strip() + "\n"


def _save_suite_report(suite: TestSuiteDraft, steps: list[str]) -> Path:
    path = _suite_report_path(suite.suite_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_build_suite_report(suite, steps), encoding="utf-8")
    return path


def _render_suite_report(suite: TestSuiteDraft) -> None:
    report_path = _suite_report_path(suite.suite_id)
    if not report_path.is_file():
        return
    with st.expander("Suite 总报告", expanded=False):
        st.caption(f"报告文件：{report_path}")
        st.markdown(report_path.read_text(encoding="utf-8", errors="replace"))


def _route_asset_table_rows(assets: list[RouteNodeAsset]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for asset in assets:
        rows.append(
            {
                "资产 ID": asset.asset_id,
                "标题": asset.title,
                "状态": "可用" if asset.status == "active" else "已归档",
                "依赖资产": ", ".join(asset.depends_on_assets),
                "起点": asset.start,
                "终点": asset.end,
                "已有 DSL": bool(asset.action_dsl.strip()),
                "使用次数": asset.use_count,
                "更新时间": asset.updated_at,
                "来源路径": asset.source_route_id,
            }
        )
    return rows


def _route_asset_match_rows(matches: list[object]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for match in matches:
        asset = match.asset
        rows.append(
            {
                "匹配分": f"{match.score:.2f}",
                "推荐原因": match.reason,
                "资产 ID": asset.asset_id,
                "标题": asset.title,
                "终点": asset.end,
                "依赖资产": ", ".join(asset.depends_on_assets),
                "已有 DSL": bool(asset.action_dsl.strip()),
                "更新时间": asset.updated_at,
            }
        )
    return rows


def _route_asset_option_label(asset: RouteNodeAsset) -> str:
    suffix = asset.end or asset.start or asset.updated_at or "-"
    return f"{asset.asset_id} | {asset.title} | {suffix}"


def _runner_route_asset_save_block_reason(*, case_id: str) -> str:
    if not st.session_state.runner_success:
        return "只有 Runner PASS 后才能存为全局节点。"
    if st.session_state.get("runner_success_case_id") != case_id:
        return "最近一次 Runner PASS 不属于当前加载目标，请先为当前目标运行 Runner。"
    current_code = normalize_generated_code_for_runner(st.session_state.generated_code.strip())
    if st.session_state.get("runner_success_code_snapshot", "").strip() != current_code.strip():
        return "生成代码在 Runner PASS 后发生过变化，请重新运行 Runner 并通过后再存为全局节点。"
    action_dsl = st.session_state.get("generator_action_dsl", "").strip()
    if not action_dsl:
        return "当前没有 Action DSL，不能存为可自动复用的全局节点。请重新运行 Generator 生成 DSL 后再跑 Runner。"
    try:
        parse_action_plan_json(action_dsl)
    except ValueError as exc:
        return f"当前 Action DSL 无法解析，不能存为全局节点：{exc}"
    return ""


def _runner_route_asset_defaults(instruction: str) -> dict[str, object]:
    suite = _suite_from_state()
    route = _active_route()
    draft = _draft_by_id(suite, st.session_state.get("active_architect_draft_id", ""))
    active_assets = expand_route_asset_chain(_active_route_asset_ids())
    last_active_asset = active_assets[-1] if active_assets else None

    title = ""
    node_instruction = instruction
    start = ""
    end = ""
    checkpoint = RouteCheckpoint()
    source_route_id = ""
    source_suite_id = ""
    source_route_chain: list[str] = []

    if route:
        title = route.title
        node_instruction = route.instruction
        start = route.start
        end = route.end
        checkpoint = route.checkpoint
        source_route_id = route.route_id
        source_suite_id = suite.suite_id if suite else ""
        source_route_chain = [item.route_id for item in _route_chain_for_id(suite, route.route_id)]
    elif draft:
        title = draft.title
        node_instruction = draft.instruction
        start = draft.starts_from
        end = draft.success_criteria[0] if draft.success_criteria else ""
        checkpoint = RouteCheckpoint(visible_texts=draft.success_criteria[:3])
        source_suite_id = suite.suite_id if suite else ""
    else:
        title = normalize_instruction(instruction)[:40] or "Runner 通过节点"

    if last_active_asset and not start:
        start = last_active_asset.end or last_active_asset.title

    return {
        "title": title or "Runner 通过节点",
        "instruction": node_instruction,
        "start": start,
        "end": end,
        "checkpoint": checkpoint,
        "source_suite_id": source_suite_id,
        "source_route_id": source_route_id,
        "source_route_chain": source_route_chain,
    }


def _render_save_runner_pass_as_route_asset(*, initial_url: str, instruction: str, case_id: str) -> None:
    return

    # Route assets are no longer promoted from Runner results.
    if not st.session_state.runner_success:
        return

    defaults = _runner_route_asset_defaults(instruction)
    block_reason = _runner_route_asset_save_block_reason(case_id=case_id)
    active_dependency_ids = _active_route_asset_ids()

    with st.expander("存为全局节点", expanded=False):
        st.caption("把这次 Runner PASS 的路径和 Action DSL 保存成全局可复用节点，后续新需求可以自动匹配或手动拼接。")
        if block_reason:
            st.warning(_format_agent_failure(block_reason, failed_stage="Runner"))
            return

        checkpoint = defaults["checkpoint"]
        assert isinstance(checkpoint, RouteCheckpoint)
        with st.form(f"runner_route_asset_form_{case_id}"):
            node_title = st.text_input(
                "节点标题",
                value=str(defaults["title"]),
                key=f"runner_route_asset_title_{case_id}",
            )
            node_instruction = st.text_area(
                "节点说明 / 可复用目标",
                value=str(defaults["instruction"]),
                height=90,
                key=f"runner_route_asset_instruction_{case_id}",
            )
            node_cols = st.columns([1, 1])
            with node_cols[0]:
                node_start = st.text_input(
                    "起点",
                    value=str(defaults["start"]),
                    key=f"runner_route_asset_start_{case_id}",
                )
            with node_cols[1]:
                node_end = st.text_input(
                    "终点 / 检查点",
                    value=str(defaults["end"]),
                    key=f"runner_route_asset_end_{case_id}",
                )
            checkpoint_url_hint = st.text_input(
                "检查点 URL 提示",
                value=checkpoint.url_hint,
                key=f"runner_route_asset_url_hint_{case_id}",
            )
            checkpoint_visible_texts = st.text_area(
                "检查点可见文本，每行一条",
                value="\n".join(checkpoint.visible_texts),
                height=80,
                key=f"runner_route_asset_visible_texts_{case_id}",
            )
            checkpoint_notes = st.text_area(
                "检查点备注",
                value=checkpoint.notes,
                height=70,
                key=f"runner_route_asset_notes_{case_id}",
            )
            node_tags = st.text_input(
                "标签，用逗号分隔",
                value="runner-pass",
                key=f"runner_route_asset_tags_{case_id}",
            )
            depend_on_current_assets = st.checkbox(
                "作为当前生效节点流程的子节点保存",
                value=bool(active_dependency_ids),
                disabled=not active_dependency_ids,
                key=f"runner_route_asset_depend_on_assets_{case_id}",
                help="如果这次 Runner 是在全局节点流程之后继续完成的，建议勾选，这样新节点会自动带上父节点链。",
            )
            submitted = st.form_submit_button("存为全局节点")

        if submitted:
            try:
                action_dsl = st.session_state.generator_action_dsl.strip()
                parse_action_plan_json(action_dsl)
                asset_id = route_asset_id_for(
                    initial_url,
                    node_title,
                    node_instruction,
                    node_end,
                    source_suite_id=str(defaults["source_suite_id"]),
                    source_route_id=str(defaults["source_route_id"]),
                )
                asset = RouteNodeAsset(
                    asset_id=asset_id,
                    title=node_title,
                    instruction=node_instruction,
                    initial_url=initial_url,
                    depends_on_assets=active_dependency_ids if depend_on_current_assets else [],
                    source_suite_id=str(defaults["source_suite_id"]),
                    source_route_id=str(defaults["source_route_id"]),
                    source_route_chain=list(defaults["source_route_chain"]),
                    start=node_start,
                    end=node_end,
                    checkpoint=RouteCheckpoint(
                        url_hint=checkpoint_url_hint,
                        visible_texts=_split_lines(checkpoint_visible_texts),
                        notes=checkpoint_notes,
                    ),
                    plan_markdown=st.session_state.plan_text,
                    action_dsl=action_dsl,
                    generated_code=st.session_state.runner_success_code_snapshot,
                    runner_run_dir=st.session_state.runner_success_run_dir,
                    tags=_comma_or_line_values(node_tags),
                    notes="Manually saved from a Runner PASS result.",
                )
                saved_asset = save_route_asset(asset)
                st.session_state.route_asset_notice = f"已将当前 Runner PASS 存为全局节点 {saved_asset.asset_id}。"
                st.session_state.architect_notice = st.session_state.route_asset_notice
                st.rerun()
            except ValueError as exc:
                st.warning(_format_agent_failure(f"保存全局节点失败：{exc}", failed_stage="Runner"))


def _render_route_asset_library(
    *,
    initial_url: str,
    instruction: str,
    suite: TestSuiteDraft | None = None,
) -> None:
    st.info("Agent 不再维护全局前置节点资产库；请在测试平台用例图中配置前置节点。")
    return

    # Legacy route-asset UI below is intentionally unreachable.
    pending_flow = st.session_state.get("route_asset_pending_flow_editor")
    if pending_flow is not None:
        st.session_state.route_asset_flow_editor = str(pending_flow)
        st.session_state.route_asset_pending_flow_editor = None

    with st.expander("全局节点资产库", expanded=bool(_selected_route_asset_ids() or _active_architect_route_asset_ids())):
        if st.session_state.get("route_asset_notice"):
            st.success(st.session_state.route_asset_notice)
            st.session_state.route_asset_notice = ""
        if not _route_asset_reuse_enabled():
            st.info("当前复用策略不是“全局节点流程”。应用节点流程后，策略会自动切换为“全局节点流程”。")

        same_url_only = st.checkbox("只看当前 URL 的节点资产", value=True, key="route_asset_same_url_only")
        assets = list_route_assets(initial_url if same_url_only else None)
        if assets:
            st.dataframe(_route_asset_table_rows(assets), hide_index=True, width="stretch", height=180)
        else:
            st.caption("还没有可用的全局节点资产。共享路径 Runner PASS 后会自动沉淀到这里。")

        matches = match_route_assets(initial_url, instruction, limit=8)
        st.markdown("##### 自动匹配")
        if matches:
            st.dataframe(_route_asset_match_rows(matches), hide_index=True, width="stretch", height=160)
            best_asset_id = matches[0].asset.asset_id
            best_flow = "\n".join(asset.asset_id for asset in expand_route_asset_chain([best_asset_id]))
            if st.button("使用最高分推荐填入节点流程", key="route_asset_use_best_match"):
                st.session_state.route_asset_pending_flow_editor = best_flow
                st.session_state.route_asset_notice = f"已填入推荐节点流程：{best_asset_id}。请检查后点击“应用节点流程到当前目标”。"
                st.rerun()
        else:
            st.caption("当前测试需求暂未匹配到节点资产。")

        st.markdown("##### 手动拼节点流程")
        if assets:
            selected_to_append = st.multiselect(
                "从资产库选择要追加的节点",
                options=[asset.asset_id for asset in assets],
                format_func=lambda asset_id: _route_asset_option_label(
                    next((asset for asset in assets if asset.asset_id == asset_id), assets[0])
                ),
                key="route_asset_append_multiselect",
            )
            if st.button("追加选中节点到流程", disabled=not selected_to_append, key="route_asset_append_selected"):
                current = _parse_route_asset_flow(st.session_state.get("route_asset_flow_editor", ""))
                appended: list[str] = []
                seen = set(current)
                for asset_id in selected_to_append:
                    for asset in expand_route_asset_chain([asset_id]):
                        if asset.asset_id not in seen:
                            seen.add(asset.asset_id)
                            appended.append(asset.asset_id)
                st.session_state.route_asset_pending_flow_editor = "\n".join([*current, *appended])
                st.rerun()

        flow_text = st.text_area(
            "节点流程（每行一个资产 ID，按从上到下顺序执行）",
            key="route_asset_flow_editor",
            height=100,
            help="可以手动增删 asset_id；选择子节点时会自动展开它的父节点依赖。",
        )
        flow_ids = _parse_route_asset_flow(flow_text)
        expanded_assets = expand_route_asset_chain(flow_ids)
        if expanded_assets:
            st.caption(f"展开后的执行链：{_route_asset_chain_label(flow_ids)}")
            st.dataframe(_route_asset_table_rows(expanded_assets), hide_index=True, width="stretch", height=140)
        selected_ids = _selected_route_asset_ids()
        flow_cols = st.columns([1, 1, 2])
        with flow_cols[0]:
            if st.button("应用节点流程到当前目标", disabled=not flow_ids, key="route_asset_apply_flow"):
                _clear_case_assets_from_state()
                st.session_state.selected_route_asset_ids = flow_ids
                _set_reuse_strategy("route_assets")
                st.session_state.reuse_summary = ""
                st.session_state.reuse_diff = ""
                loaded_artifacts = _apply_route_asset_artifacts_to_current_work(
                    flow_ids,
                    instruction=instruction,
                    initial_url=initial_url,
                    full_coverage=True,
                )
                mark_route_assets_used(flow_ids)
                route_asset_notice_message = (
                    f"已应用 {len(expanded_assets)} 个全局节点资产，并加载到当前 Planner/Generator：{', '.join(loaded_artifacts)}。"
                    if loaded_artifacts
                    else f"已应用 {len(expanded_assets)} 个全局节点资产，但这些资产没有可加载的 plan/Action DSL/code。"
                )
                st.session_state.route_asset_notice = route_asset_notice_message or (
                    f"已应用 {len(expanded_assets)} 个全局节点资产，并切换到“全局节点流程”策略。"
                    "Planner/Generator 会把它作为当前目标的前置链路。"
                )
                st.rerun()
        with flow_cols[1]:
            if st.button("清空节点流程", disabled=not (flow_ids or selected_ids), key="route_asset_clear_flow"):
                st.session_state.selected_route_asset_ids = []
                st.session_state.route_asset_pending_flow_editor = ""
                if _reuse_strategy() == "route_assets":
                    _set_reuse_strategy("auto")
                st.session_state.route_asset_notice = "已清空当前节点流程。"
                st.rerun()
        with flow_cols[2]:
            if selected_ids:
                st.caption(f"当前已应用：{_route_asset_chain_label(selected_ids)}")
            else:
                st.caption("当前没有应用全局节点流程。")

        if suite:
            st.markdown("##### 从当前套件沉淀")
            can_promote = any(
                route.status in {"runner_passed", *VERIFIED_STATUSES}
                and route.action_dsl.strip()
                and route.generated_code_origin.strip().lower() not in {"healer", "manual", "request"}
                for route in suite.route_fragments
            )
            if st.button("沉淀当前套件已通过共享路径", disabled=not can_promote, key=f"promote_suite_routes_{suite.suite_id}"):
                promoted = promote_passed_routes_from_suite(suite, initial_url=initial_url)
                st.session_state.route_asset_notice = (
                    f"已沉淀 {len(promoted)} 个全局节点资产。"
                    if promoted
                    else "当前套件没有可沉淀的 Runner PASS 共享路径。"
                )
                st.rerun()
            st.caption("共享路径 Runner PASS 时也会自动沉淀；这个按钮用于补沉淀旧结果。")

        with st.expander("手动新增节点资产", expanded=False):
            with st.form("manual_route_asset_form", clear_on_submit=True):
                manual_title = st.text_input("节点标题")
                manual_instruction = st.text_area("节点说明 / Planner 目标", height=80)
                manual_start = st.text_input("起点")
                manual_end = st.text_input("终点 / 检查点")
                manual_texts = st.text_area("检查点可见文本，每行一条", height=80)
                manual_tags = st.text_input("标签，用逗号分隔")
                manual_action_dsl = st.text_area("Action DSL（可选；有 DSL 才能自动执行）", height=120)
                manual_submitted = st.form_submit_button("保存节点资产")
            if manual_submitted:
                try:
                    if manual_action_dsl.strip():
                        parse_action_plan_json(manual_action_dsl)
                    checkpoint = RouteCheckpoint(
                        visible_texts=_split_lines(manual_texts),
                    )
                    asset = RouteNodeAsset(
                        asset_id=route_asset_id_for(initial_url, manual_title, manual_instruction, manual_end),
                        title=manual_title,
                        instruction=manual_instruction,
                        initial_url=initial_url,
                        start=manual_start,
                        end=manual_end,
                        checkpoint=checkpoint,
                        action_dsl=manual_action_dsl.strip(),
                        tags=_comma_or_line_values(manual_tags),
                        notes="Manually created in the asset library UI.",
                    )
                    saved_asset = save_route_asset(asset)
                    st.session_state.route_asset_notice = f"已保存节点资产 {saved_asset.asset_id}。"
                    st.rerun()
                except ValueError as exc:
                    st.warning(_format_agent_failure(f"节点资产保存失败：{exc}", failed_stage="Architect"))

        with st.expander("归档节点资产", expanded=False):
            archive_candidates = list_route_assets(initial_url if same_url_only else None)
            if archive_candidates:
                archive_asset_id = st.selectbox(
                    "选择要归档的节点资产",
                    options=[asset.asset_id for asset in archive_candidates],
                    format_func=lambda asset_id: _route_asset_option_label(
                        next((asset for asset in archive_candidates if asset.asset_id == asset_id), archive_candidates[0])
                    ),
                    key="route_asset_archive_select",
                )
                archive_confirmed = st.checkbox("确认归档", key="route_asset_archive_confirm")
                if st.button("归档节点资产", disabled=not archive_confirmed, key="route_asset_archive_button"):
                    archived = archive_route_asset(archive_asset_id)
                    st.session_state.route_asset_notice = (
                        f"已归档节点资产 {archive_asset_id}。" if archived else f"没有找到节点资产 {archive_asset_id}。"
                    )
                    st.rerun()
            else:
                st.caption("没有可归档的节点资产。")


def _route_checkpoint_review_notes(route: RouteFragment) -> list[str]:
    notes: list[str] = []
    endpoint_text = normalize_instruction(
        "\n".join(
            [
                route.title,
                route.instruction,
                route.start,
                route.end,
                route.checkpoint.url_hint,
                route.checkpoint.notes,
            ]
        )
    )
    unrelated_texts = [
        text
        for text in route.checkpoint.visible_texts
        if text.strip() and normalize_instruction(text) not in endpoint_text
    ]
    if unrelated_texts:
        notes.append(
            "检查点文本可能不属于当前路径终点："
            + "、".join(unrelated_texts[:3])
            + "。请确认这些文本是在该共享路径结束后已经可见的，而不是后续功能页的文本。"
        )
    if route.end and not route.checkpoint.visible_texts and not route.checkpoint.url_hint and not route.checkpoint.notes:
        notes.append("该路径有终点描述，但没有检查点文本、URL 提示或备注；Runner 可能缺少明确成功标准。")
    return notes


def _route_context_markdown(route: RouteFragment, *, include_plan: bool = True) -> str:
    lines = [
        f"- 路径 ID：{route.route_id}",
        f"- 标题：{route.title}",
        f"- 状态：{route.status}",
        f"- 路径说明：{route.instruction}",
    ]
    if route.depends_on_route:
        lines.append(f"- 依赖路径：{route.depends_on_route}")
    if route.start:
        lines.append(f"- 起点：{route.start}")
    if route.end:
        lines.append(f"- 终点/检查点：{route.end}")
    if route.checkpoint.url_hint:
        lines.append(f"- URL 提示：{route.checkpoint.url_hint}")
    if route.checkpoint.visible_texts:
        lines.append(f"- 预期可见检查点文本：{', '.join(route.checkpoint.visible_texts)}")
    if route.checkpoint.notes:
        lines.append(f"- 检查点备注：{route.checkpoint.notes}")
    for note in _route_checkpoint_review_notes(route):
        lines.append(f"- 人工复核提示：{note}")
    if route.runner_run_dir:
        lines.append(f"- 最近 Runner 证据：{route.runner_run_dir}")
    route_reusable_action_dsl = _route_reusable_action_dsl(route)
    if route_reusable_action_dsl:
        lines.append("- 已有验证通过的路径 Action DSL，可用于确定性组合。")
    else:
        lines.append("- 该路径还没有 Action DSL；需要先生成并 Runner 通过后才能组合复用。")
    if route.depends_on_assets and route_reusable_action_dsl and not route.action_dsl.strip():
        lines.append(f"- Covered by global route assets: {_route_asset_chain_label(route.depends_on_assets)}")
    if include_plan and route.plan_markdown:
        lines.extend(["", "路径计划摘录：", route.plan_markdown[:4000]])
    return redact_sensitive_text("\n".join(lines))


def _active_draft_setup_route() -> RouteFragment | None:
    suite = _suite_from_state()
    draft = _draft_by_id(suite, st.session_state.get("active_architect_draft_id", ""))
    if not draft or not draft.depends_on_route:
        return None
    return _route_by_id(suite, draft.depends_on_route)


def _active_draft_setup_routes() -> list[RouteFragment]:
    suite = _suite_from_state()
    draft = _draft_by_id(suite, st.session_state.get("active_architect_draft_id", ""))
    if not draft or not draft.depends_on_route:
        return []
    return _route_chain_for_id(suite, draft.depends_on_route)


def _active_route_parent_route() -> RouteFragment | None:
    suite = _suite_from_state()
    route = _active_route()
    if not route or not route.depends_on_route:
        return None
    return _route_by_id(suite, route.depends_on_route)


def _active_route_setup_routes() -> list[RouteFragment]:
    suite = _suite_from_state()
    route = _active_route()
    if not route or not route.depends_on_route:
        return []
    return _route_chain_for_id(suite, route.depends_on_route)


def _route_chain_label(routes: list[RouteFragment]) -> str:
    return " -> ".join(route.route_id for route in routes if route.route_id)


def _route_chain_context_markdown(routes: list[RouteFragment]) -> str:
    if not routes:
        return ""
    if len(routes) == 1:
        return _route_context_markdown(routes[0])
    lines = [
        "共享路径依赖链（按执行顺序）：",
        _route_chain_label(routes),
    ]
    for route in routes:
        lines.extend(
            [
                "",
                f"### {route.route_id} | {route.title}",
                _route_context_markdown(route),
            ]
        )
    return redact_sensitive_text("\n".join(lines))


def _parse_route_asset_flow(value: str) -> list[str]:
    asset_ids: list[str] = []
    seen: set[str] = set()
    for line in value.splitlines():
        match = re.search(r"\basset_[0-9a-f]{12}\b", line.strip())
        if not match:
            continue
        asset_id = match.group(0)
        if asset_id not in seen:
            seen.add(asset_id)
            asset_ids.append(asset_id)
    return asset_ids


def _selected_route_asset_ids() -> list[str]:
    ids = st.session_state.get("selected_route_asset_ids", [])
    if not isinstance(ids, list):
        return []
    return _dedupe_route_asset_ids([str(value) for value in ids])


def _dedupe_route_asset_ids(ids: list[str]) -> list[str]:
    selected: list[str] = []
    seen: set[str] = set()
    for value in ids:
        asset_id = str(value)
        if re.fullmatch(r"asset_[0-9a-f]{12}", asset_id) and asset_id not in seen:
            seen.add(asset_id)
            selected.append(asset_id)
    return selected


def _reuse_strategy() -> str:
    return _valid_reuse_strategy(st.session_state.get("reuse_strategy"))


def _route_asset_reuse_enabled() -> bool:
    return _reuse_strategy() in {"auto", "route_assets"}


def _active_architect_route_asset_ids() -> list[str]:
    suite = _suite_from_state()
    if not suite:
        return []
    route_id = st.session_state.get("active_architect_route_id", "")
    if route_id:
        return route_asset_ids_for_route(suite, route_id)
    draft_id = st.session_state.get("active_architect_draft_id", "")
    if draft_id:
        return route_asset_ids_for_draft(suite, draft_id)
    return []


def _active_route_asset_ids() -> list[str]:
    return []

    # Legacy local route-asset selection is intentionally unreachable.
    if not _route_asset_reuse_enabled():
        return []
    return _dedupe_route_asset_ids([*_active_architect_route_asset_ids(), *_selected_route_asset_ids()])


def _case_reuse_disabled_reason() -> str:
    strategy = _reuse_strategy()
    if strategy == "auto" and _active_route_asset_ids():
        return (
            "Auto reuse is active because the loaded Architect draft/route matched global route assets. "
            "Full historical-case reuse is hidden to avoid mixing two reuse sources. "
            "To use historical-case reuse instead, clear the global asset flow or change the reuse strategy in Settings."
        )
    if strategy == "none":
        return "当前复用策略是“不使用复用”，相似历史案例入口已隐藏。"
    if strategy == "route_assets":
        return "当前复用策略是“全局节点流程”，完整历史用例复用入口已隐藏。"
    return ""


def _case_reuse_enabled() -> bool:
    return not _case_reuse_disabled_reason()


def _selected_route_asset_context() -> str:
    return ""

    # Legacy local route-asset context is intentionally unreachable.
    return compose_asset_context_markdown(_active_route_asset_ids())


def _selected_route_asset_action_dsl() -> str:
    return ""

    # Legacy local route-asset DSL composition is intentionally unreachable.
    return compose_asset_action_dsl(_active_route_asset_ids())


def _route_asset_chain_label(asset_ids: list[str]) -> str:
    assets = expand_route_asset_chain(asset_ids)
    if not assets:
        return ""
    return " -> ".join(f"{asset.asset_id}({asset.title})" for asset in assets)


def _workflow_stage() -> str:
    return _valid_workflow_stage(st.session_state.get("workflow_stage"))


def _workflow_stage_statuses(suite: TestSuiteDraft | None) -> dict[str, str]:
    auto_status_payload = st.session_state.get("auto_agent_status_payload") or {}
    if auto_status_payload:
        auto_status = (
            f"{_auto_status_with_verdict(auto_status_payload)} / "
            f"{_auto_stage_zh(str(auto_status_payload.get('current_stage') or ''))}"
        )
    elif st.session_state.get("auto_agent_job_id"):
        auto_status = "已启动"
    else:
        auto_status = "未启动"

    if suite:
        route_count = len(suite.route_fragments)
        draft_count = len(suite.drafts)
        done_count = sum(1 for draft in suite.drafts if _status_is_done(draft.status))
        architect_status = f"{draft_count} 草案 / {route_count} 路径 / {done_count} 完成"
    else:
        architect_status = "未拆分"

    if st.session_state.plan_text.strip():
        if st.session_state.plan_approved:
            planner_status = "计划已批准"
        elif st.session_state.get("planner_confidence") == "partial":
            planner_status = "有部分计划草稿"
        else:
            planner_status = "有计划草稿"
    else:
        planner_status = "未生成计划"

    if st.session_state.generated_code.strip():
        generator_status = "代码已生成"
    elif st.session_state.generator_action_dsl.strip():
        generator_status = "有 DSL 无代码"
    else:
        generator_status = "未生成代码"

    if st.session_state.runner_success is True:
        runner_status = "PASS"
    elif st.session_state.runner_success is False:
        runner_status = "FAIL"
    else:
        runner_status = "未运行"

    if st.session_state.healed_code.strip():
        healer_status = "有修复代码"
    elif st.session_state.last_healer_run_dir:
        healer_status = "已运行"
    else:
        healer_status = "未运行"

    return {
        "auto": auto_status,
        "architect": architect_status,
        "planner": planner_status,
        "generator": generator_status,
        "runner": runner_status,
        "healer": healer_status,
    }


def _recommended_workflow_stage(suite: TestSuiteDraft | None) -> tuple[str, str]:
    if not st.session_state.get("auto_agent_job_id") and not suite and not st.session_state.plan_text.strip():
        return "auto", "输入目标后可先使用一键全自动流程；需要调试时再切到分阶段页面。"
    if not suite and not st.session_state.plan_text.strip():
        return "architect", "先拆分需求，得到草案、共享路径和可复用节点候选。"
    if not st.session_state.plan_text.strip():
        return "planner", "还没有测试计划，下一步运行 Planner。"
    if not st.session_state.plan_approved and st.session_state.get("require_approval") and not st.session_state.get("max_permission_mode"):
        return "planner", "计划还没批准，先在 Planner 页确认并批准。"
    if not st.session_state.generated_code.strip():
        return "generator", "计划已经准备好，下一步运行 Generator 生成代码。"
    if st.session_state.runner_success is not True:
        return "runner", "代码已经准备好，下一步运行 Runner 得到最终 PASS/FAIL。"
    return "runner", "最近一次 Runner 已通过，可以保存用例或存为全局节点。"


def _render_workflow_nav(*, suite: TestSuiteDraft | None, active_instruction: str) -> str:
    st.markdown(
        """
        <style>
        .st-key-workflow_sticky_switcher {
            position: sticky;
            top: 0.35rem;
            z-index: 999;
            background: rgba(255, 255, 255, 0.96);
            box-shadow: 0 6px 20px rgba(15, 23, 42, 0.08);
        }
        @media (prefers-color-scheme: dark) {
            .st-key-workflow_sticky_switcher {
                background: rgba(14, 17, 23, 0.96);
            }
        }
        .workflow-sticky-marker { display: none; }
        .workflow-caption { color: rgba(49, 51, 63, 0.75); font-size: 0.86rem; }
        </style>
        """,
        unsafe_allow_html=True,
    )

    pending_stage = st.session_state.get("pending_workflow_stage_widget", "")
    if pending_stage:
        st.session_state.workflow_stage_widget = _valid_workflow_stage(pending_stage)
        st.session_state.pending_workflow_stage_widget = ""
    elif "workflow_stage_widget" not in st.session_state:
        st.session_state.workflow_stage_widget = _workflow_stage()
    else:
        st.session_state.workflow_stage_widget = _valid_workflow_stage(st.session_state.workflow_stage_widget)

    statuses = _workflow_stage_statuses(suite)
    recommended_stage, recommendation = _recommended_workflow_stage(suite)

    with st.container(border=True, key="workflow_sticky_switcher"):
        st.markdown('<span class="workflow-sticky-marker"></span>', unsafe_allow_html=True)
        nav_cols = st.columns([3, 2])
        with nav_cols[0]:
            st.radio(
                "阶段导航",
                options=list(WORKFLOW_STAGES),
                format_func=lambda stage: WORKFLOW_STAGE_LABELS[stage],
                horizontal=True,
                key="workflow_stage_widget",
                on_change=_persist_workflow_stage_widget_change,
                label_visibility="collapsed",
            )
        with nav_cols[1]:
            active_label = WORKFLOW_STAGE_LABELS[_valid_workflow_stage(st.session_state.workflow_stage_widget)]
            st.caption(f"当前阶段：{active_label}")
            st.caption(f"推荐下一步：{WORKFLOW_STAGE_LABELS[recommended_stage]} · {recommendation}")
        st.session_state.workflow_stage = _valid_workflow_stage(st.session_state.workflow_stage_widget)

        status_cols = st.columns(len(WORKFLOW_STAGES))
        for index, stage in enumerate(WORKFLOW_STAGES):
            with status_cols[index]:
                st.caption(WORKFLOW_STAGE_LABELS[stage])
                st.write(statuses[stage])

        action_cols = st.columns([1, 1, 4])
        with action_cols[0]:
            if st.button("跳到推荐阶段", disabled=_workflow_stage() == recommended_stage):
                _set_workflow_stage(recommended_stage)
                st.rerun()
        with action_cols[1]:
            if st.button("回到拆分"):
                _set_workflow_stage("architect")
                st.rerun()
        with action_cols[2]:
            preview = normalize_instruction(active_instruction)
            st.caption(f"当前需求：{preview[:120] if preview else '未填写'}")

    return _workflow_stage()


def _render_floating_workflow_switcher(active_stage: str) -> None:
    st.markdown(
        """
        <style>
        .stApp {
            padding-bottom: 4.5rem;
        }
        .st-key-workflow_floating_switcher {
            position: fixed !important;
            left: 50% !important;
            bottom: 1.05rem !important;
            transform: translateX(-50%) !important;
            z-index: 2147483000 !important;
            width: min(44rem, calc(100vw - 2rem)) !important;
            max-width: calc(100vw - 2rem) !important;
            border: 1px solid rgba(49, 51, 63, 0.18);
            border-radius: 10px;
            background: rgba(255, 255, 255, 0.97);
            box-shadow: 0 10px 30px rgba(15, 23, 42, 0.18);
            overflow-x: auto;
            white-space: nowrap;
            padding: 0.28rem 0.38rem;
        }
        .st-key-workflow_floating_switcher > div {
            width: 100%;
        }
        .st-key-workflow_floating_switcher [data-testid="stHorizontalBlock"] {
            gap: 0.35rem;
            align-items: center;
        }
        .st-key-workflow_floating_switcher button {
            border-radius: 8px;
            min-width: 5.2rem;
            white-space: nowrap;
        }
        .workflow-floating-native-marker {
            display: none;
        }
        @media (prefers-color-scheme: dark) {
            .st-key-workflow_floating_switcher {
                background: rgba(240, 240, 245, 0.95);
                border-color: rgba(250, 250, 250, 0.18);
            }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    with st.container(border=False, key="workflow_floating_switcher"):
        st.markdown('<span class="workflow-floating-native-marker"></span>', unsafe_allow_html=True)
        columns = st.columns(len(WORKFLOW_STAGES))
        for index, stage in enumerate(WORKFLOW_STAGES):
            label = WORKFLOW_STAGE_LABELS[stage].split(". ", 1)[-1]
            is_active = stage == active_stage
            button_label = f"● {label}" if is_active else label
            with columns[index]:
                if st.button(
                    button_label,
                    key=f"workflow_float_stage_{stage}",
                    disabled=is_active,
                    type="primary" if is_active else "secondary",
                    use_container_width=True,
                ):
                    _set_workflow_stage(stage)
                    st.rerun()


def _action_step_key(step: object) -> str:
    if hasattr(step, "model_dump_json"):
        return step.model_dump_json(by_alias=True, exclude_none=True)
    return json.dumps(step, ensure_ascii=False, sort_keys=True)


def _steps_start_with(steps: list[object], prefix: list[object]) -> bool:
    if len(prefix) > len(steps):
        return False
    return [_action_step_key(step) for step in steps[: len(prefix)]] == [
        _action_step_key(step) for step in prefix
    ]


def _compose_setup_route_action_dsl(routes: list[RouteFragment]) -> str:
    combined_steps: list[object] = []
    combined_notes: list[str] = []
    route_ids: list[str] = []
    for route in routes:
        route_action_dsl = _route_reusable_action_dsl(route)
        if not route_action_dsl:
            return ""
        try:
            plan = parse_action_plan_json(route_action_dsl)
        except ValueError:
            return ""
        route_ids.append(route.route_id)
        if _steps_start_with(plan.steps, combined_steps):
            combined_steps = list(plan.steps)
        else:
            combined_steps.extend(plan.steps)
        combined_notes.extend(plan.notes)
        combined_notes.append(f"Reused verified route fragment: {route.route_id}.")
    if not combined_steps:
        return ""
    combined_notes.append(f"Composed shared route dependency chain: {' -> '.join(route_ids)}.")
    return action_plan_to_json(ActionPlan(steps=combined_steps, notes=combined_notes))


def _compose_action_dsl_sequence(action_dsls: list[tuple[str, str]]) -> str:
    combined_steps: list[object] = []
    combined_notes: list[str] = []
    labels: list[str] = []
    for raw_dsl, label in action_dsls:
        if not raw_dsl.strip():
            continue
        try:
            plan = parse_action_plan_json(raw_dsl)
        except ValueError:
            return ""
        labels.append(label)
        if _steps_start_with(plan.steps, combined_steps):
            combined_steps = list(plan.steps)
        else:
            combined_steps.extend(plan.steps)
        combined_notes.extend(plan.notes)
        combined_notes.append(f"Composed setup source: {label}.")
    if not combined_steps:
        return ""
    combined_notes.append(f"Composed setup sequence: {' -> '.join(labels)}.")
    return action_plan_to_json(ActionPlan(steps=combined_steps, notes=combined_notes))


def _active_draft_prepared_route_context() -> str:
    return _route_chain_context_markdown(_active_draft_setup_routes())


def _active_draft_dependencies_context() -> str:
    suite = _suite_from_state()
    draft = _draft_by_id(suite, st.session_state.get("active_architect_draft_id", ""))
    return _draft_dependencies_context_markdown(suite, draft)


def _active_draft_dependency_chain() -> list[TestCaseDraft]:
    suite = _suite_from_state()
    draft = _draft_by_id(suite, st.session_state.get("active_architect_draft_id", ""))
    return _draft_dependency_chain_for_draft(suite, draft)


def _active_draft_prepared_context() -> str:
    parts = [
        _active_draft_prepared_route_context(),
        _active_draft_dependencies_context(),
    ]
    return "\n\n".join(part for part in parts if part.strip())


def _active_route_prepared_context() -> str:
    return _route_chain_context_markdown(_active_route_setup_routes())


def _active_work_prepared_route_context() -> str:
    parts = [_selected_route_asset_context()]
    if st.session_state.get("active_architect_route_id"):
        parts.append(_active_route_prepared_context())
    else:
        parts.append(_active_draft_prepared_context())
    return "\n\n".join(part for part in parts if part.strip())


def _active_draft_setup_action_dsl() -> str:
    return _compose_setup_route_action_dsl(_active_draft_setup_routes())


def _active_route_setup_action_dsl() -> str:
    return _compose_setup_route_action_dsl(_active_route_setup_routes())


def _active_work_setup_action_dsl() -> str:
    asset_dsl = _selected_route_asset_action_dsl()
    if st.session_state.get("active_architect_route_id"):
        work_dsl = _active_route_setup_action_dsl()
    else:
        work_dsl = _active_draft_setup_action_dsl()
    return _compose_action_dsl_sequence(
        [
            (asset_dsl, "global route node assets"),
            (work_dsl, "architect shared route chain"),
        ]
    )


def _active_work_missing_dependency_message() -> str:
    selected_asset_ids = _active_route_asset_ids()
    if selected_asset_ids:
        assets = expand_route_asset_chain(selected_asset_ids)
        if not assets:
            return "当前节点流程没有找到可用的全局节点资产，请重新选择或清空节点流程。"
        for asset in assets:
            if not asset.action_dsl.strip():
                return f"全局节点资产 {asset.asset_id}（{asset.title}）还没有 Runner 通过的 Action DSL，不能作为自动前置步骤。"
            try:
                parse_action_plan_json(asset.action_dsl)
            except ValueError as exc:
                return f"全局节点资产 {asset.asset_id}（{asset.title}）的 Action DSL 无法解析：{exc}"

    def dependency_problem(routes: list[RouteFragment], *, owner: str) -> str:
        for route in routes:
            route_action_dsl = _route_reusable_action_dsl(route)
            if not route_action_dsl:
                return (
                    f"{owner} 的依赖链 {_route_chain_label(routes)} 中，路径 {route.route_id} "
                    "还没有 Runner 通过的 Action DSL。"
                )
            try:
                parse_action_plan_json(route_action_dsl)
            except ValueError as exc:
                return f"{owner} 的依赖链中，路径 {route.route_id} 的 Action DSL 无法解析：{exc}"
        return ""

    if st.session_state.get("active_architect_route_id"):
        route = _active_route()
        return dependency_problem(
            _active_route_setup_routes(),
            owner=f"共享路径 {route.route_id}" if route else "当前共享路径",
        )
    suite = _suite_from_state()
    draft = _draft_by_id(suite, st.session_state.get("active_architect_draft_id", ""))
    draft_dependency_problem = _draft_dependency_block_reason(suite, draft)
    if draft_dependency_problem:
        return draft_dependency_problem
    return dependency_problem(
        _active_draft_setup_routes(),
        owner=f"用例 {draft.draft_id}" if draft else "当前用例",
    )


def _split_lines(value: str) -> list[str]:
    return [line.strip() for line in value.splitlines() if line.strip()]


def _comma_or_line_values(value: str) -> list[str]:
    parts = re.split(r"[\n,，]+", value)
    return [part.strip() for part in parts if part.strip()]


def _save_edited_draft(
    *,
    suite: TestSuiteDraft,
    draft: TestCaseDraft,
    provider: str,
    model: str,
    status: str | None = None,
) -> TestSuiteDraft:
    payload = draft.model_dump()
    payload.update(
        {
            "title": st.session_state.get(f"draft_title_{draft.draft_id}", draft.title),
            "instruction": st.session_state.get(f"draft_instruction_{draft.draft_id}", draft.instruction),
            "depends_on_route": st.session_state.get(f"draft_depends_on_route_{draft.draft_id}", draft.depends_on_route),
            "depends_on_drafts": _comma_or_line_values(
                st.session_state.get(
                    f"draft_depends_on_drafts_{draft.draft_id}",
                    "\n".join(draft.depends_on_drafts),
                )
            ),
            "starts_from": st.session_state.get(f"draft_starts_from_{draft.draft_id}", draft.starts_from),
            "priority": st.session_state.get(f"draft_priority_{draft.draft_id}", draft.priority),
            "risk_level": st.session_state.get(f"draft_risk_{draft.draft_id}", draft.risk_level),
            "automatable": bool(st.session_state.get(f"draft_automatable_{draft.draft_id}", draft.automatable)),
            "requires_human_confirmation": bool(
                st.session_state.get(
                    f"draft_requires_confirmation_{draft.draft_id}",
                    draft.requires_human_confirmation,
                )
            ),
            "success_criteria": _split_lines(
                st.session_state.get(
                    f"draft_success_criteria_{draft.draft_id}",
                    "\n".join(draft.success_criteria),
                )
            ),
            "preconditions": _split_lines(
                st.session_state.get(
                    f"draft_preconditions_{draft.draft_id}",
                    "\n".join(draft.preconditions),
                )
            ),
            "data_requirements": _split_lines(
                st.session_state.get(
                    f"draft_data_requirements_{draft.draft_id}",
                    "\n".join(draft.data_requirements),
                )
            ),
            "tags": _comma_or_line_values(
                st.session_state.get(f"draft_tags_{draft.draft_id}", ", ".join(draft.tags))
            ),
            "notes": st.session_state.get(f"draft_notes_{draft.draft_id}", draft.notes),
            "status": status or draft.status,
        }
    )
    updated = TestCaseDraft.model_validate(payload)
    semantic_changed = (
        updated.title != draft.title
        or updated.instruction != draft.instruction
        or updated.depends_on_route != draft.depends_on_route
        or updated.depends_on_drafts != draft.depends_on_drafts
        or updated.starts_from != draft.starts_from
        or updated.priority != draft.priority
        or updated.risk_level != draft.risk_level
        or updated.automatable != draft.automatable
        or updated.requires_human_confirmation != draft.requires_human_confirmation
        or updated.success_criteria != draft.success_criteria
        or updated.preconditions != draft.preconditions
        or updated.data_requirements != draft.data_requirements
        or updated.tags != draft.tags
        or updated.notes != draft.notes
    )
    if status is None and semantic_changed and (
        draft.status in {ROUTE_COVERED_STATUS, "runner_passed", *VERIFIED_STATUSES}
        or bool(draft.covered_by_route)
    ):
        updated = updated.model_copy(
            update={
                "status": "draft",
                "verified_case_id": "",
                "covered_by_route": "",
                "runner_run_dir": "",
                "last_error": "",
            }
        )
    saved = save_suite_draft(
        _replace_draft_in_suite(suite, updated),
        llm_provider=provider,
        llm_model=model,
    )
    _store_architect_suite(saved)
    return saved


def _save_edited_route(
    *,
    suite: TestSuiteDraft,
    route: RouteFragment,
    provider: str,
    model: str,
) -> tuple[TestSuiteDraft, bool]:
    checkpoint = RouteCheckpoint(
        url_hint=st.session_state.get(f"route_checkpoint_url_hint_{route.route_id}", route.checkpoint.url_hint).strip(),
        visible_texts=_split_lines(
            st.session_state.get(
                f"route_checkpoint_visible_texts_{route.route_id}",
                "\n".join(route.checkpoint.visible_texts),
            )
        ),
        notes=st.session_state.get(f"route_checkpoint_notes_{route.route_id}", route.checkpoint.notes).strip(),
    )
    payload = route.model_dump()
    payload.update(
        {
            "title": st.session_state.get(f"route_title_{route.route_id}", route.title).strip(),
            "instruction": st.session_state.get(f"route_instruction_{route.route_id}", route.instruction).strip(),
            "depends_on_route": st.session_state.get(
                f"route_depends_on_route_{route.route_id}",
                route.depends_on_route,
            ).strip(),
            "start": st.session_state.get(f"route_start_{route.route_id}", route.start).strip(),
            "end": st.session_state.get(f"route_end_{route.route_id}", route.end).strip(),
            "checkpoint": checkpoint,
        }
    )
    edited = RouteFragment.model_validate(payload)
    semantic_changed = (
        edited.title != route.title
        or edited.instruction != route.instruction
        or edited.depends_on_route != route.depends_on_route
        or edited.start != route.start
        or edited.end != route.end
        or edited.checkpoint != route.checkpoint
    )
    if semantic_changed:
        edited = _clear_route_artifacts(edited)
    suite_to_save = _replace_route_in_suite(suite, edited)
    if semantic_changed:
        affected_route_ids = _route_and_descendant_ids(suite, route.route_id)
        suite_to_save = suite_to_save.model_copy(
            update={
                "route_fragments": [
                    _clear_route_artifacts(item)
                    if item.route_id in affected_route_ids and item.route_id != edited.route_id
                    else item
                    for item in suite_to_save.route_fragments
                ],
                "drafts": [
                    _clear_draft_route_coverage(draft)
                    if draft.covered_by_route in affected_route_ids and draft.status not in VERIFIED_STATUSES
                    else draft
                    for draft in suite_to_save.drafts
                ],
            }
        )
    saved = save_suite_draft(
        suite_to_save,
        llm_provider=provider,
        llm_model=model,
    )
    _store_architect_suite(saved)
    st.session_state.pending_architect_selected_route_id = edited.route_id
    if st.session_state.get("active_architect_route_id") == route.route_id:
        st.session_state.active_architect_route_instruction = edited.instruction
        st.session_state.active_case_instruction = edited.instruction
        st.session_state.pending_instruction_editor_value = edited.instruction
        st.session_state.active_architect_loaded_label = f"共享路径：{edited.route_id} | {edited.title}"
        if semantic_changed:
            _clear_case_assets_from_state()
    return saved, semantic_changed


def _apply_case_draft_to_current_goal(suite: TestSuiteDraft, draft: TestCaseDraft) -> None:
    _load_architect_draft_into_current_goal(suite, draft)


def _run_architect(
    *,
    instruction: str,
    initial_url: str,
    provider: str,
    model: str,
    max_drafts: int,
) -> TestArchitectResult:
    result = _run_async(
        run_architect_agent(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=provider,
            llm_model=model,
            max_drafts=max_drafts,
            max_permission_mode=st.session_state.get("max_permission_mode", False),
        )
    )
    st.session_state.architect_summary = result.summary
    st.session_state.architect_error = result.error or ""
    st.session_state.architect_raw_output = result.raw_output
    st.session_state.architect_steps = result.steps
    if result.suite:
        _store_architect_suite(result.suite)
    return result


def _render_architect_tab(*, initial_url: str, instruction: str, provider: str, model: str) -> None:
    st.subheader("测试架构师（Architect）")
    st.write(
        "将一个宽泛测试需求拆分成小用例草案。"
        "Architect 不浏览页面、不生成代码、也不运行测试。"
    )
    st.caption(
        "草案套件保存在 case_drafts/ 下；Runner 通过的已验证用例仍保存在 cases/ 下。"
    )
    st.number_input(
        "最大用例草案数",
        min_value=3,
        max_value=30,
        step=1,
        key="architect_max_drafts",
        help="Architect 针对一个总需求最多生成多少条用例草案。",
    )

    recent_suites = list_suite_drafts(initial_url=initial_url, limit=8)
    if recent_suites:
        with st.expander("此 URL 最近的草案套件", expanded=False):
            st.dataframe(
                suite_summary_rows(recent_suites),
                hide_index=True,
                width="stretch",
            )
            selected_suite_id = st.selectbox(
                "加载草案套件",
                options=[suite.suite_id for suite in recent_suites],
                format_func=lambda suite_id: next(
                    (
                        f"{suite.updated_at or '未知时间'} | {len(suite.drafts)} 条草案 | {suite_id}"
                        for suite in recent_suites
                        if suite.suite_id == suite_id
                    ),
                    suite_id,
                ),
                key="architect_recent_suite_select",
            )
            if st.button("加载选中的草案套件"):
                selected_suite = next(suite for suite in recent_suites if suite.suite_id == selected_suite_id)
                _store_architect_suite(selected_suite)
                st.session_state.architect_notice = f"已加载草案套件 {selected_suite.suite_id}。"
                st.rerun()

    if st.button("将总需求拆分成小需求", type="primary"):
        with st.spinner("Architect 正在拆分用例草案..."):
            _run_architect(
                instruction=instruction,
                initial_url=initial_url,
                provider=provider,
                model=model,
                max_drafts=_clamp_architect_max_drafts(st.session_state.architect_max_drafts),
            )
        st.rerun()

    if st.session_state.architect_notice:
        st.success(st.session_state.architect_notice)
    if st.session_state.architect_error:
        st.warning(_format_agent_failure(st.session_state.architect_error, failed_stage="Architect"))
    if st.session_state.architect_summary:
        st.info(st.session_state.architect_summary)

    suite = _suite_from_state()
    _render_route_asset_library(initial_url=initial_url, instruction=instruction, suite=suite)
    if not suite:
        _render_steps("Architect 步骤：", st.session_state.architect_steps)
        return

    st.markdown("#### 用例套件")
    st.caption(f"套件 ID：{suite.suite_id}")
    st.caption(f"更新时间：{suite.updated_at or '未知时间'}")
    _render_suite_progress(suite)
    st.info(
        "Recommended flow: load a case draft below and continue Planner/Generator/Runner. "
        "Shared route fragments are setup/navigation checkpoints. If a shared route row shows "
        "`Asset runnable=True` or `Artifact source=global assets`, it is already covered by global assets "
        "and does not need to be rerun unless you want to refresh that shared route asset."
    )
    if suite.route_fragments:
        st.markdown("#### 共享路径片段")
        st.dataframe(_route_table_rows(suite), hide_index=True, width="stretch", height=180)
        route_ids = [route.route_id for route in suite.route_fragments]
        pending_selected_route_id = st.session_state.get("pending_architect_selected_route_id", "")
        if pending_selected_route_id in route_ids:
            st.session_state.architect_selected_route_id = pending_selected_route_id
        st.session_state.pending_architect_selected_route_id = ""
        if st.session_state.get("architect_selected_route_id") not in route_ids:
            st.session_state.architect_selected_route_id = route_ids[0]
        selected_route_id = st.selectbox(
            "选择要验证的共享路径",
            options=route_ids,
            format_func=lambda route_id: next(
                (
                    f"{route.status} | {route.title}"
                    for route in suite.route_fragments
                    if route.route_id == route_id
                ),
                route_id,
            ),
            key="architect_selected_route_id",
        )
        selected_route = next(route for route in suite.route_fragments if route.route_id == selected_route_id)
        with st.expander("已选路径详情", expanded=False):
            st.markdown(_route_context_markdown(selected_route))
        for note in _route_checkpoint_review_notes(selected_route):
            st.warning(note)
        with st.form(f"architect_route_form_{selected_route.route_id}"):
            st.text_input(
                "路径标题",
                value=selected_route.title,
                key=f"route_title_{selected_route.route_id}",
            )
            st.text_area(
                "发送给 Planner 的共享路径目标",
                value=selected_route.instruction,
                height=110,
                key=f"route_instruction_{selected_route.route_id}",
            )
            st.text_input(
                "依赖路径",
                value=selected_route.depends_on_route,
                key=f"route_depends_on_route_{selected_route.route_id}",
            )
            route_cols_for_form = st.columns([1, 1])
            with route_cols_for_form[0]:
                st.text_input(
                    "起点",
                    value=selected_route.start,
                    key=f"route_start_{selected_route.route_id}",
                )
            with route_cols_for_form[1]:
                st.text_input(
                    "终点",
                    value=selected_route.end,
                    key=f"route_end_{selected_route.route_id}",
                )
            st.text_input(
                "检查点 URL 提示",
                value=selected_route.checkpoint.url_hint,
                key=f"route_checkpoint_url_hint_{selected_route.route_id}",
            )
            st.text_area(
                "检查点可见文本，每行一条",
                value="\n".join(selected_route.checkpoint.visible_texts),
                height=90,
                key=f"route_checkpoint_visible_texts_{selected_route.route_id}",
            )
            st.text_area(
                "检查点备注",
                value=selected_route.checkpoint.notes,
                height=70,
                key=f"route_checkpoint_notes_{selected_route.route_id}",
            )
            save_route_edits = st.form_submit_button("保存路径修改")
        if save_route_edits:
            try:
                saved, changed = _save_edited_route(
                    suite=suite,
                    route=selected_route,
                    provider=provider,
                    model=model,
                )
                st.session_state.architect_notice = (
                    f"已保存共享路径 {selected_route.route_id} 的修改。"
                    + ("旧 plan/code/DSL/Runner 证据已清空，状态已回到 draft。" if changed else "没有检测到语义变化。")
                )
                st.rerun()
            except ValueError as exc:
                st.session_state.architect_error = str(exc)
                st.rerun()
        route_can_approve = _route_can_be_approved(selected_route)
        route_can_load = _route_can_be_loaded(selected_route)
        coverage_refresh_available = any(_status_is_done(route.status) for route in suite.route_fragments)
        route_cols = st.columns([1, 1, 1, 2])
        with route_cols[0]:
            if st.button(
                "批准路径",
                disabled=not route_can_approve,
                key=f"approve_route_{selected_route.route_id}",
            ):
                saved = _mark_architect_route_status(
                    suite_id=suite.suite_id,
                    route_id=selected_route.route_id,
                    status="approved",
                )
                if saved:
                    _store_architect_suite(saved)
                    st.session_state.pending_architect_selected_route_id = selected_route.route_id
                    st.session_state.architect_notice = f"已批准共享路径 {selected_route.route_id}。"
                st.rerun()
            st.caption(_route_approval_hint(selected_route))
        with route_cols[1]:
            if st.button(
                "加载路径到 Planner",
                disabled=not route_can_load,
                key=f"load_route_{selected_route.route_id}",
            ):
                latest_suite = _suite_from_state() or suite
                latest_route = _route_by_id(latest_suite, selected_route.route_id) or selected_route
                _load_architect_route_into_current_goal(latest_suite, latest_route)
                st.rerun()
            st.caption(_route_load_hint(selected_route))
        with route_cols[2]:
            if st.button(
                "刷新路径覆盖",
                disabled=not coverage_refresh_available,
                key=f"refresh_route_coverage_{suite.suite_id}",
            ):
                refreshed_suite, covered_ids = mark_passed_route_covered_drafts(suite_id=suite.suite_id)
                if refreshed_suite:
                    _store_architect_suite(refreshed_suite)
                    st.session_state.pending_architect_selected_route_id = selected_route.route_id
                st.session_state.architect_notice = (
                    f"已标记 {len(covered_ids)} 条草案由已通过的共享路径覆盖。"
                    if covered_ids
                    else "没有新的草案需要标记为路径覆盖。"
                )
                st.rerun()
            st.caption("只有存在 Runner 通过的共享路径时才需要刷新。")
        with route_cols[3]:
            st.caption("请先验证共享路径；依赖它的小用例可以复用 Runner 已通过的路径 DSL。")
    queue_cols = st.columns([1, 1, 1, 2])
    with queue_cols[0]:
        approve_all_label = "批准全部可进流水线草案" if st.session_state.get("max_permission_mode") else "批准全部安全草案"
        max_permission_mode = bool(st.session_state.get("max_permission_mode"))
        approvable_draft_count = sum(
            1
            for draft in suite.drafts
            if draft.status == "draft"
            and draft.automatable
            and (draft.risk_level != "blocked" if max_permission_mode else draft.risk_level == "readonly")
        )
        if st.button(approve_all_label, disabled=approvable_draft_count == 0):
            saved, count = _approve_all_safe_drafts(suite)
            _store_architect_suite(saved)
            approved_scope = "可进流水线" if st.session_state.get("max_permission_mode") else "只读且可进流水线"
            st.session_state.architect_notice = f"已批准 {count} 条{approved_scope}的草案。"
            st.rerun()
        st.caption(
            f"当前有 {approvable_draft_count} 条可批量批准。"
            if approvable_draft_count
            else "没有可批量批准的草案。"
        )
    with queue_cols[1]:
        next_draft = _next_loadable_draft(suite)
        if st.button("加载下一条已批准草案", disabled=next_draft is None):
            if next_draft:
                _load_architect_draft_into_current_goal(suite, next_draft)
            st.rerun()
        st.caption("会选择下一条尚未完成且可进入流水线的草案。")
    with queue_cols[2]:
        if st.button("一键运行已批准队列", disabled=not _suite_has_runnable_work(suite)):
            with st.spinner("Suite Runner 正在按依赖顺序运行已批准队列..."):
                suite_steps = _run_suite_queue(
                    suite=suite,
                    initial_url=initial_url,
                    provider=provider,
                    model=model,
                )
                latest_suite = _suite_from_state() or suite
                suite_report_path = _save_suite_report(latest_suite, suite_steps)
            st.session_state.architect_steps = [*st.session_state.architect_steps, *suite_steps]
            st.session_state.architect_notice = f"Suite Runner 已结束；总报告已保存：{suite_report_path}。"
            st.rerun()
        st.caption("按依赖顺序自动执行 Planner → Generator → Runner，失败即停止。")
    with queue_cols[3]:
        active_draft_id = st.session_state.get("active_architect_draft_id") or "-"
        active_route_id = st.session_state.get("active_architect_route_id") or "-"
        st.caption(f"当前草案：{active_draft_id}")
        st.caption(f"当前路径：{active_route_id}")

    _render_suite_report(suite)

    st.markdown("#### 用例草案")
    quick_add_open = bool(st.session_state.get("show_quick_add_draft")) or not bool(suite.drafts)
    draft_toolbar_cols = st.columns([1, 4])
    with draft_toolbar_cols[0]:
        if suite.drafts:
            toggle_label = "收起新增" if quick_add_open else "新增草案"
            if st.button(toggle_label, key=f"toggle_quick_add_draft_{suite.suite_id}"):
                st.session_state.show_quick_add_draft = not quick_add_open
                st.rerun()
        else:
            st.caption("先新增一条草案")
    with draft_toolbar_cols[1]:
        st.caption("新增和删除都在这张表附近完成；详情区只用于查看、编辑和加载当前选中的草案。")

    if quick_add_open:
        with st.form(f"architect_add_draft_form_{suite.suite_id}", clear_on_submit=True):
            new_draft_title = st.text_input("草案标题", key=f"new_draft_title_{suite.suite_id}")
            new_draft_instruction = st.text_area(
                "发送给 Planner 的单用例需求",
                height=100,
                key=f"new_draft_instruction_{suite.suite_id}",
            )
            add_cols = st.columns([1, 1, 1, 2])
            with add_cols[0]:
                new_draft_priority = st.selectbox(
                    "优先级",
                    options=["P0", "P1", "P2"],
                    index=1,
                    key=f"new_draft_priority_{suite.suite_id}",
                )
            with add_cols[1]:
                add_risk_options = ["readonly", "state_changing", "destructive", "blocked"]
                new_draft_risk = st.selectbox(
                    "操作风险",
                    options=add_risk_options,
                    index=0,
                    format_func=_draft_risk_label,
                    key=f"new_draft_risk_{suite.suite_id}",
                )
            with add_cols[2]:
                new_draft_automatable = st.checkbox(
                    "可进入流水线",
                    value=True,
                    key=f"new_draft_automatable_{suite.suite_id}",
                )
            with add_cols[3]:
                new_draft_depends_on_route = st.text_input(
                    "依赖路径",
                    key=f"new_draft_depends_on_route_{suite.suite_id}",
                )
            new_draft_depends_on_drafts = st.text_area(
                "依赖用例（草案 ID 或标题，每行一条）",
                height=70,
                key=f"new_draft_depends_on_drafts_{suite.suite_id}",
            )
            new_draft_success_criteria = st.text_area(
                "成功标准，每行一条",
                height=80,
                key=f"new_draft_success_criteria_{suite.suite_id}",
                help="留空时会自动补一条通用成功标准。",
            )
            add_draft_submitted = st.form_submit_button("新增草案")
        if add_draft_submitted:
            try:
                saved, new_draft_id = _add_manual_draft_to_suite(
                    suite=suite,
                    title=new_draft_title,
                    instruction=new_draft_instruction,
                    priority=new_draft_priority,
                    risk_level=new_draft_risk,
                    automatable=bool(new_draft_automatable),
                    depends_on_route=new_draft_depends_on_route,
                    depends_on_drafts=_comma_or_line_values(new_draft_depends_on_drafts),
                    success_criteria=_split_lines(new_draft_success_criteria),
                    provider=provider,
                    model=model,
                )
                st.session_state.architect_notice = f"已新增草案 {new_draft_id}。"
                st.rerun()
            except ValueError as exc:
                st.session_state.architect_error = str(exc)
                st.rerun()

    draft_table_rows = _draft_table_editor_rows(suite)
    if draft_table_rows:
        disabled_columns = [column for column in draft_table_rows[0] if column != "删除"]
        edited_draft_table = st.data_editor(
            draft_table_rows,
            hide_index=True,
            width="stretch",
            height=260,
            key=f"architect_draft_table_editor_{suite.suite_id}_{suite.updated_at or ''}",
            disabled=disabled_columns,
            column_config={
                "删除": st.column_config.CheckboxColumn(
                    "删除",
                    help="勾选后点击下方按钮删除这些草案。",
                )
            },
        )
        delete_draft_ids = [
            str(row.get("草案 ID") or "")
            for row in _edited_table_records(edited_draft_table)
            if bool(row.get("删除")) and str(row.get("草案 ID") or "")
        ]
        if delete_draft_ids:
            dependent_count = sum(
                1
                for draft in suite.drafts
                if draft.draft_id not in delete_draft_ids
                and any(dependency_id in delete_draft_ids for dependency_id in draft.depends_on_drafts)
            )
            delete_cols = st.columns([1, 3])
            with delete_cols[0]:
                delete_checked_confirmed = st.checkbox(
                    f"确认删除 {len(delete_draft_ids)} 条",
                    key=f"delete_checked_drafts_confirm_{suite.suite_id}",
                )
            with delete_cols[1]:
                if st.button(
                    "删除勾选草案",
                    disabled=not delete_checked_confirmed,
                    key=f"delete_checked_drafts_{suite.suite_id}",
                ):
                    _delete_drafts_from_suite(
                        suite=suite,
                        draft_ids=delete_draft_ids,
                        provider=provider,
                        model=model,
                    )
                    dependency_note = f"，并从 {dependent_count} 条草案的依赖里移除它" if dependent_count else ""
                    st.session_state.architect_notice = f"已删除 {len(delete_draft_ids)} 条草案{dependency_note}。"
                    st.rerun()
                st.caption("只删除草案，不删除已经保存的验证用例、Runner 证据或历史报告。")

    active_drafts = suite.drafts
    if not active_drafts:
        st.info("这个套件还没有草案。")
        return

    draft_ids = [draft.draft_id for draft in active_drafts]
    pending_selected_draft_id = st.session_state.get("pending_architect_selected_draft_id", "")
    if pending_selected_draft_id in draft_ids:
        st.session_state.architect_selected_draft_id = pending_selected_draft_id
    st.session_state.pending_architect_selected_draft_id = ""
    if st.session_state.get("architect_selected_draft_id") not in draft_ids:
        st.session_state.architect_selected_draft_id = draft_ids[0]
    selected_draft_id = st.selectbox(
        "选择要查看的用例草案",
        options=draft_ids,
        format_func=lambda draft_id: next(
            (
                f"{draft.priority} | {_draft_risk_label(draft.risk_level)} | {_draft_status_label(draft.status)} | {draft.title}"
                for draft in active_drafts
                if draft.draft_id == draft_id
            ),
            draft_id,
        ),
        key="architect_selected_draft_id",
    )
    selected_draft = next(draft for draft in active_drafts if draft.draft_id == selected_draft_id)

    with st.form(f"architect_draft_form_{selected_draft.draft_id}"):
        st.text_input("草案标题", value=selected_draft.title, key=f"draft_title_{selected_draft.draft_id}")
        st.text_area(
            "发送给 Planner 的单用例需求",
            value=selected_draft.instruction,
            height=120,
            key=f"draft_instruction_{selected_draft.draft_id}",
        )
        st.text_input(
            "依赖路径",
            value=selected_draft.depends_on_route,
            key=f"draft_depends_on_route_{selected_draft.draft_id}",
        )
        st.text_area(
            "依赖用例（草案 ID 或标题，每行一条）",
            value="\n".join(selected_draft.depends_on_drafts),
            height=70,
            key=f"draft_depends_on_drafts_{selected_draft.draft_id}",
        )
        st.text_input(
            "起始检查点",
            value=selected_draft.starts_from,
            key=f"draft_starts_from_{selected_draft.draft_id}",
        )
        cols = st.columns([1, 1, 1, 1])
        with cols[0]:
            st.selectbox(
                "优先级",
                options=["P0", "P1", "P2"],
                index=["P0", "P1", "P2"].index(selected_draft.priority),
                key=f"draft_priority_{selected_draft.draft_id}",
            )
        with cols[1]:
            risk_options = ["readonly", "state_changing", "destructive", "blocked"]
            st.selectbox(
                "操作风险",
                options=risk_options,
                index=risk_options.index(selected_draft.risk_level),
                format_func=_draft_risk_label,
                key=f"draft_risk_{selected_draft.draft_id}",
            )
        with cols[2]:
            st.checkbox(
                "可进入流水线",
                value=selected_draft.automatable,
                key=f"draft_automatable_{selected_draft.draft_id}",
            )
        with cols[3]:
            st.checkbox(
                "人工确认",
                value=selected_draft.requires_human_confirmation,
                key=f"draft_requires_confirmation_{selected_draft.draft_id}",
            )
        st.text_area(
            "成功标准，每行一条",
            value="\n".join(selected_draft.success_criteria),
            height=110,
            key=f"draft_success_criteria_{selected_draft.draft_id}",
        )
        st.text_area(
            "前置条件，每行一条",
            value="\n".join(selected_draft.preconditions),
            height=80,
            key=f"draft_preconditions_{selected_draft.draft_id}",
        )
        st.text_area(
            "数据要求，每行一条",
            value="\n".join(selected_draft.data_requirements),
            height=80,
            key=f"draft_data_requirements_{selected_draft.draft_id}",
        )
        st.text_input("标签", value=", ".join(selected_draft.tags), key=f"draft_tags_{selected_draft.draft_id}")
        st.text_area("备注", value=selected_draft.notes, height=80, key=f"draft_notes_{selected_draft.draft_id}")
        save_edits = st.form_submit_button("保存草案修改")

    if save_edits:
        try:
            saved = _save_edited_draft(
                suite=suite,
                draft=selected_draft,
                provider=provider,
                model=model,
            )
            st.session_state.architect_notice = f"已保存草案修改到 {saved.suite_id}。"
            st.rerun()
        except ValueError as exc:
            st.session_state.architect_error = str(exc)
            st.rerun()

    action_cols = st.columns([1, 1, 2])
    can_load = selected_draft.automatable and selected_draft.risk_level != "blocked"
    selected_done = _status_is_done(selected_draft.status)
    selected_dependency_block_reason = "" if selected_done else _draft_dependency_block_reason(suite, selected_draft)
    if not can_load:
        st.warning("这条草案被标记为不可进入流水线或阻塞，请作为人工/需求项保留。")
    elif selected_dependency_block_reason:
        st.warning(selected_dependency_block_reason)
    elif selected_draft.risk_level in {"state_changing", "destructive"}:
        if st.session_state.get("max_permission_mode"):
            st.warning("高权限模式已开启：这条草案可能改变数据，Runner 会按测试目标执行。请确认测试环境可承受这些变更。")
        else:
            st.warning("这条草案可能改变数据。加载到 Planner 仅用于评审，不要自动运行。")

    with action_cols[0]:
        if selected_draft.status == ROUTE_COVERED_STATUS:
            load_label = "加载已覆盖草案"
        elif selected_done:
            load_label = "加载已验证草案"
        else:
            load_label = "批准并加载到 Planner"
        if st.button(load_label, disabled=not can_load or bool(selected_dependency_block_reason)):
            if selected_done:
                _load_architect_draft_into_current_goal(suite, selected_draft)
            else:
                saved = _save_edited_draft(
                    suite=suite,
                    draft=selected_draft,
                    provider=provider,
                    model=model,
                    status="approved",
                )
                approved_draft = next(draft for draft in saved.drafts if draft.draft_id == selected_draft.draft_id)
                _apply_case_draft_to_current_goal(saved, approved_draft)
            st.rerun()
    with action_cols[1]:
        reject_disabled = selected_draft.status in {ROUTE_COVERED_STATUS, "runner_passed", *VERIFIED_STATUSES, "rejected"}
        if st.button("拒绝草案", disabled=reject_disabled):
            saved = _save_edited_draft(
                suite=suite,
                draft=selected_draft,
                provider=provider,
                model=model,
                status="rejected",
            )
            if st.session_state.get("active_architect_draft_id") == selected_draft.draft_id:
                _clear_active_architect_draft_link()
            st.session_state.architect_notice = f"已在 {saved.suite_id} 中拒绝草案 {selected_draft.draft_id}。"
            st.rerun()
        st.caption("已验证或已路径覆盖的草案不能直接拒绝；需要先修改使旧证据失效。")
    with action_cols[2]:
        st.caption("已验证/已覆盖草案只加载、不改状态；未完成草案会先批准再进入 Planner。删除请在上方草案表格第一列勾选。")

    if st.session_state.architect_raw_output:
        with st.expander("Architect 原始输出"):
            st.markdown(st.session_state.architect_raw_output)
    _render_steps("Architect 步骤：", st.session_state.architect_steps)


def _run_planner(
    *,
    instruction: str,
    initial_url: str,
    provider: str,
    model: str,
    revision_feedback: str = "",
    browser_headless: bool | None = None,
    explorer_enabled: bool = True,
) -> PlannerRunResult:
    active_asset_ids = _active_route_asset_ids()
    if active_asset_ids:
        mark_route_assets_used(active_asset_ids)
    result = _run_async(
        run_planner_agent(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=provider,
            llm_model=model,
            existing_plan=st.session_state.plan_text,
            revision_feedback=revision_feedback,
            browser_headless=browser_headless,
            explorer_enabled=explorer_enabled,
            prepared_case_context=_active_work_prepared_route_context(),
            setup_action_dsl=_active_work_setup_action_dsl(),
            max_permission_mode=st.session_state.get("max_permission_mode", False),
            allow_security_challenges=st.session_state.get("allow_security_challenges", False),
        )
    )
    st.session_state.planner_steps = result.steps
    st.session_state.planner_error = result.error or ""
    st.session_state.planner_tools = result.tool_names
    st.session_state.planner_connected = result.connected
    st.session_state.planner_recovery_used = result.planner_recovery_used
    st.session_state.planner_confidence = result.confidence
    if result.plan_markdown:
        st.session_state.plan_text = result.plan_markdown
        st.session_state._sync_plan_editor = True
        st.session_state.plan_approved = False
        if _active_route_matches_instruction(instruction):
            _mark_active_architect_route_status("planned", instruction=instruction, plan_markdown=result.plan_markdown)
        else:
            _mark_active_architect_draft_status("planned", instruction=instruction)
    elif result.error:
        if _active_route_matches_instruction(instruction):
            _mark_active_architect_route_status("failed", instruction=instruction, last_error=result.error)
        else:
            _mark_active_architect_draft_status("failed", instruction=instruction, last_error=result.error)
    return result


def _run_generator(
    *,
    instruction: str,
    initial_url: str,
    provider: str,
    model: str,
    case_id: str = "",
) -> GeneratedTestResult:
    active_asset_ids = _active_route_asset_ids()
    if active_asset_ids:
        mark_route_assets_used(active_asset_ids)
    approved_plan = _plan_text_input_value()
    st.session_state.plan_text = approved_plan
    result = _run_async(
        run_generator_agent(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=provider,
            llm_model=model,
            approved_plan=approved_plan,
            verify_with_runner=st.session_state.generator_live_verify_enabled,
            case_id=case_id,
            browser_headless=st.session_state.generator_headless,
            setup_action_dsl=_active_work_setup_action_dsl(),
            setup_context=_active_work_prepared_route_context(),
        )
    )
    st.session_state.generator_steps = result.steps
    st.session_state.generator_error = result.error or ""
    st.session_state.generator_output = result.raw_output
    st.session_state.generator_action_dsl = result.action_dsl
    st.session_state.generator_locator_decisions = result.locator_decisions
    st.session_state.generator_assertion_checks = result.assertion_checks
    if result.code:
        _clear_manual_generated_code_override()
        st.session_state.generated_code = result.code
        st.session_state.generated_code_origin = "generator"
        st.session_state._sync_generated_code_editor = True
        st.session_state.code_promotion_notice = ""
        _clear_current_runner_result()
        if _active_route_matches_instruction(instruction):
            _mark_active_architect_route_status(
                "generated",
                instruction=instruction,
                plan_markdown=approved_plan,
                action_dsl=result.action_dsl,
                generated_code=result.code,
            )
        else:
            _mark_active_architect_draft_status("generated", instruction=instruction)
    elif result.error:
        if _active_route_matches_instruction(instruction):
            _mark_active_architect_route_status("failed", instruction=instruction, last_error=result.error)
        else:
            _mark_active_architect_draft_status("failed", instruction=instruction, last_error=result.error)
    return result


def _run_case_adapter(
    *,
    instruction: str,
    initial_url: str,
    provider: str,
    model: str,
    source_instruction: str,
    source_plan_markdown: str,
    source_generated_code: str,
) -> CaseAdaptResult:
    return CaseAdaptResult(
        success=False,
        summary="Agent-side Smart Reuse Adapter is disabled; use platform generation_context.",
        error="CASE_REUSE_DISABLED: TEST_DATA_REQUIRED; run Planner to collect fresh page evidence.",
        steps=[
            "Case Adapter was not run because Agent-owned case reuse is removed.",
            "Planner must collect fresh page evidence before Generator runs.",
        ],
    )


def _run_runner(
    *,
    instruction: str,
    initial_url: str,
    provider: str,
    model: str,
    case_id: str,
    source_case_id: str = "",
    generated_code_override: str | None = None,
    browser_headless: bool | None = None,
    auto_heal_history: list[str] | None = None,
) -> RunnerResult:
    if generated_code_override is None:
        st.session_state.generated_code = (
            _manual_generated_code_override_value(case_id=case_id, instruction=instruction)
            or _generated_code_input_value()
        )
    else:
        st.session_state.generated_code = generated_code_override
        st.session_state.generated_code_editor = generated_code_override
    if not st.session_state.generated_code.strip() and st.session_state.generator_action_dsl.strip():
        try:
            rendered_code = _render_generated_code_from_action_dsl(
                instruction=instruction,
                initial_url=initial_url,
            )
        except Exception as exc:
            st.session_state.generator_error = (
                f"Runner 无法从 Action DSL 渲染 Playwright 代码：{type(exc).__name__}: {exc}"
            )
        else:
            if rendered_code.strip():
                st.session_state.generated_code = normalize_generated_code_for_runner(rendered_code)
                st.session_state.generated_code_editor = st.session_state.generated_code
                st.session_state.code_promotion_notice = "Runner 已从当前 Action DSL 渲染 Playwright 代码。"
    tested_code = _normalize_generated_code_state_for_runner(instruction=instruction, initial_url=initial_url)
    result = run_runner_agent(
        instruction=instruction,
        initial_url=initial_url,
        generated_code=tested_code,
        case_id=case_id,
        browser_headless=browser_headless,
    )
    st.session_state.runner_success = result.success
    st.session_state.runner_summary = result.summary
    st.session_state.runner_error = result.error or ""
    st.session_state.runner_steps = result.steps
    st.session_state.runner_exit_code = result.exit_code
    st.session_state.runner_command = result.command
    st.session_state.runner_spec_path = result.spec_path
    st.session_state.runner_output_dir = result.output_dir
    st.session_state.runner_stdout = result.stdout
    st.session_state.runner_stderr = result.stderr
    st.session_state.runner_trace_paths = result.trace_paths
    st.session_state.runner_screenshots = result.screenshots
    st.session_state.runner_videos = result.videos
    st.session_state.runner_error_context_paths = result.error_context_paths
    st.session_state.runner_error_context_texts = result.error_context_texts
    st.session_state.runner_report_markdown = result.report_markdown
    st.session_state.runner_report_path = result.report_path
    base_failure_context = _failure_context_from_runner(result, auto_heal_history=auto_heal_history)
    artifact = save_run_artifact(
        stage="runner",
        result=result,
        initial_url=initial_url,
        instruction=instruction,
        llm_provider="none",
        llm_model="playwright",
        case_id=case_id,
        source_case_id=source_case_id,
        plan_markdown=st.session_state.plan_text,
        generated_code=st.session_state.generated_code,
        failure_context=base_failure_context,
    )
    st.session_state.last_runner_run_dir = str(artifact.run_dir)
    if result.success:
        st.session_state.runner_success_case_id = case_id
        st.session_state.runner_success_code_snapshot = tested_code
        st.session_state.runner_success_run_dir = str(artifact.run_dir)
        if _active_route_matches_instruction(instruction):
            active_suite_id = st.session_state.get("active_architect_suite_id", "")
            active_route_id = st.session_state.get("active_architect_route_id", "")
            _mark_active_architect_route_status(
                "runner_passed",
                instruction=instruction,
                plan_markdown=st.session_state.plan_text,
                action_dsl=st.session_state.generator_action_dsl,
                generated_code=tested_code,
                runner_run_dir=str(artifact.run_dir),
            )
            covered_saved, covered_ids = mark_route_covered_drafts(
                suite_id=active_suite_id,
                route_id=active_route_id,
                runner_run_dir=str(artifact.run_dir),
            )
            if covered_saved and st.session_state.get("architect_suite_id") == covered_saved.suite_id:
                _store_architect_suite(covered_saved)
            coverage_note = f"已标记 {len(covered_ids)} 条路径覆盖草案。" if covered_ids else ""
            st.session_state.case_notice = (
                f"共享路径 Runner PASS。路径产物已保存到套件 {active_suite_id}。{coverage_note}"
            )
        else:
            try:
                _auto_save_runner_passed_case(
                    initial_url=initial_url,
                    instruction=instruction,
                    provider=provider,
                    model=model,
                    tested_code=tested_code,
                    runner_run_dir=str(artifact.run_dir),
                )
            except (OSError, ValueError) as exc:
                st.session_state.case_notice = f"Runner PASS，但自动保存失败：{exc}"
                _mark_active_architect_draft_status(
                    "runner_passed",
                    instruction=instruction,
                    runner_run_dir=str(artifact.run_dir),
                    last_error=f"自动保存失败：{exc}",
                )
        _clear_failure_triage()
    else:
        _clear_runner_pass_snapshot()
        if _active_route_matches_instruction(instruction):
            _mark_active_architect_route_status(
                "failed",
                instruction=instruction,
                last_error=result.error or result.summary,
                runner_run_dir=str(artifact.run_dir),
            )
        else:
            _mark_active_architect_draft_status(
                "failed",
                instruction=instruction,
                last_error=result.error or result.summary,
                runner_run_dir=str(artifact.run_dir),
            )
    if artifact.report_path.is_file():
        report_text = artifact.report_path.read_text(encoding="utf-8", errors="replace")
        result.report_markdown = report_text
        result.report_path = str(artifact.report_path)
        st.session_state.runner_report_markdown = report_text
        st.session_state.runner_report_path = str(artifact.report_path)
    archived_screenshots = sorted(
        str(path)
        for path in artifact.screenshots_dir.glob("*")
        if path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
    )
    if archived_screenshots:
        result.screenshots = archived_screenshots
        st.session_state.runner_screenshots = archived_screenshots
    st.session_state.failure_context = _failure_context_from_runner(
        result,
        runner_run_dir=str(artifact.run_dir),
        auto_heal_history=auto_heal_history,
    )
    if result.success:
        _clear_failure_triage()
    else:
        triage = triage_runner_failure(
            result,
            generated_code=tested_code,
            action_dsl=st.session_state.generator_action_dsl,
            approved_plan=st.session_state.plan_text,
            failure_context=st.session_state.failure_context,
        )
        _store_failure_triage(triage)
        st.session_state.failure_context = _append_failure_triage_context(st.session_state.failure_context, triage)
        if triage.requires_codebase_change:
            record_capability_gap_event(
                source="runner_triage",
                category=triage.category,
                summary=triage.summary,
                instruction=instruction,
                initial_url=initial_url,
                run_dir=str(artifact.run_dir),
                plan_markdown=st.session_state.plan_text,
                action_dsl=st.session_state.generator_action_dsl,
                evidence=[*triage.evidence, *result.error_context_paths[:3], *result.screenshots[:3]],
            )
        (artifact.run_dir / "failure_triage.json").write_text(
            triage.model_dump_json(indent=2) + "\n",
            encoding="utf-8",
        )
    (artifact.run_dir / "failure_context.md").write_text(
        redact_sensitive_text(st.session_state.failure_context).strip() + "\n",
        encoding="utf-8",
    )
    st.session_state._sync_failure_context_editor = True
    return result


def _run_healer(
    *,
    instruction: str,
    initial_url: str,
    provider: str,
    model: str,
    case_id: str,
    source_case_id: str = "",
    failure_context_override: str | None = None,
) -> HealerRunResult:
    failure_context = failure_context_override if failure_context_override is not None else st.session_state.failure_context
    result = _run_async(
        run_healer_agent(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=provider,
            llm_model=model,
            approved_plan=st.session_state.plan_text,
            action_dsl=st.session_state.generator_action_dsl,
            generated_code=st.session_state.generated_code,
            failure_context=failure_context,
        )
    )
    st.session_state.healer_steps = result.steps
    st.session_state.healer_summary = result.summary
    st.session_state.healer_diagnosis = result.diagnosis
    st.session_state.healer_change_summary = result.change_summary
    st.session_state.healer_error = result.error or ""
    st.session_state.healer_output = result.raw_output
    if result.healed_code:
        st.session_state.healed_code = result.healed_code
        st.session_state._sync_healed_code_editor = True
        st.session_state.code_promotion_notice = ""
    artifact = save_run_artifact(
        stage="healer",
        result=result,
        initial_url=initial_url,
        instruction=instruction,
        llm_provider=provider,
        llm_model=model,
        case_id=case_id,
        source_case_id=source_case_id,
        plan_markdown=st.session_state.plan_text,
        generated_code=st.session_state.generated_code,
        failure_context=failure_context,
        extra={
            "healed_code_available": bool(result.healed_code),
            "diagnosis": result.diagnosis,
            "change_summary": result.change_summary,
        },
    )
    if result.healed_code:
        (artifact.run_dir / "healed.spec.ts").write_text(
            redact_sensitive_text(result.healed_code).strip() + "\n",
            encoding="utf-8",
        )
    st.session_state.last_healer_run_dir = str(artifact.run_dir)
    return result


def _run_auto_heal_loop(
    *,
    instruction: str,
    initial_url: str,
    provider: str,
    model: str,
    case_id: str,
    source_case_id: str = "",
    max_cycles: int = 2,
    browser_headless: bool | None = None,
) -> None:
    cycles = max(1, min(5, int(max_cycles or 1)))
    steps: list[str] = []
    history: list[str] = []
    seen_failure_fingerprints: dict[str, int] = {}
    seen_recovery_failure_fingerprints: dict[str, int] = {}
    seen_healed_code_hashes: set[str] = set()
    st.session_state.auto_heal_steps = steps
    st.session_state.auto_heal_history = history
    st.session_state.code_promotion_notice = ""

    for cycle in range(1, cycles + 1):
        triage = _current_failure_triage()
        if triage and (triage.should_rerun_generator or triage.should_rerun_planner):
            history.append(
                f"Cycle {cycle} follows triage recommended action before Healer: {triage.recommended_action}."
            )
            st.session_state.auto_heal_history = history
            _run_recommended_failure_action(
                instruction=instruction,
                initial_url=initial_url,
                provider=provider,
                model=model,
                case_id=case_id,
                source_case_id=source_case_id,
            )
            steps.extend(st.session_state.auto_recovery_steps)
            if st.session_state.runner_success:
                history.append(f"Cycle {cycle} recovery Runner PASS.")
                st.session_state.auto_heal_history = history
                break
            triage = _current_failure_triage()
            if triage and triage.healer_allowed:
                history.append(
                    f"Cycle {cycle} Planner/Generator recovery still failed; "
                    "routing the latest Runner evidence to Healer automatically."
                )
                st.session_state.auto_heal_history = history
            else:
                recovery_basis = "\n".join(
                    [
                        str(st.session_state.get("runner_summary", "")),
                        str(st.session_state.get("runner_error", "")),
                        str(st.session_state.get("failure_context", ""))[:4000],
                    ]
                )
                recovery_fingerprint = hashlib.sha256(
                    re.sub(r"\s+", " ", recovery_basis.lower()).encode("utf-8")
                ).hexdigest()[:16]
                seen_recovery_failure_fingerprints[recovery_fingerprint] = (
                    seen_recovery_failure_fingerprints.get(recovery_fingerprint, 0) + 1
                )
                if seen_recovery_failure_fingerprints[recovery_fingerprint] >= 2:
                    history.append(f"Cycle {cycle} recovery repeated the same failure fingerprint; stopped before another blind replay.")
                    st.session_state.auto_heal_history = history
                    break
                if cycle == cycles:
                    history.append(f"Cycle {cycle} recovery still failed and reached the configured guardrail.")
                    st.session_state.auto_heal_history = history
                    break
                history.append(f"Cycle {cycle} recovery still failed; using the latest Runner evidence for the next cycle.")
                st.session_state.auto_heal_history = history
                continue
        if triage and not triage.healer_allowed:
            history.append(
                f"第 {cycle} 轮跳过 Healer：自动归因将失败分类为 "
                f"{triage.category}：{triage.summary}"
            )
            st.session_state.auto_heal_history = history
            steps.append(
                "自动修复在运行 Healer 前停止：自动归因判断这不是主要适合 Healer 修复的问题。"
                f"推荐动作：{triage.recommended_action}。"
            )
            st.session_state.code_promotion_notice = (
                f"自动归因建议执行 {triage.recommended_action}，而不是继续下一轮 Healer。"
            )
            break

        steps.append(f"自动修复第 {cycle}/{cycles} 轮：正在运行 Healer。")
        healer_result = _run_healer(
            instruction=instruction,
            initial_url=initial_url,
            provider=provider,
            model=model,
            case_id=case_id,
            source_case_id=source_case_id,
        )
        if healer_result.diagnosis:
            history.append(f"第 {cycle} 轮诊断：{healer_result.diagnosis}")
        if healer_result.change_summary:
            history.append(f"第 {cycle} 轮尝试修复：{healer_result.change_summary}")
        st.session_state.auto_heal_history = history

        if not healer_result.success or not healer_result.healed_code.strip():
            history.append(
                "第 "
                f"{cycle} 轮在 Runner 前停止：Healer 没有产出有效修复代码："
                f"{healer_result.error or healer_result.summary}"
            )
            st.session_state.auto_heal_history = history
            steps.append(
                "自动修复停止：Healer 没有产出有效修复代码："
                f"{healer_result.error or healer_result.summary}"
            )
            break

        healed_code_hash = hashlib.sha256(healer_result.healed_code.strip().encode("utf-8")).hexdigest()[:16]
        if healed_code_hash in seen_healed_code_hashes:
            history.append(f"第 {cycle} 轮停止：Healer 返回了重复的代码版本。")
            st.session_state.auto_heal_history = history
            steps.append("自动修复停止：Healer 再次返回了相同的修复代码。")
            st.session_state.code_promotion_notice = (
                "自动修复因重复代码候选而停止；系统已保留最新 Runner 证据，避免继续盲目重跑。"
            )
            break
        seen_healed_code_hashes.add(healed_code_hash)

        validation_error = _apply_healed_code_to_generated(healer_result.healed_code)
        if validation_error:
            st.session_state.healer_error = f"Healer 输出未应用：{validation_error}"
            history.append(f"第 {cycle} 轮修复代码未通过提升校验：{validation_error}")
            st.session_state.auto_heal_history = history
            steps.append(f"自动修复停止：修复代码未通过校验：{validation_error}")
            break

        st.session_state.healer_error = ""
        steps.append(f"自动修复第 {cycle}/{cycles} 轮：已将 Healer 输出应用到 Generator 代码。")
        steps.append(f"自动修复第 {cycle}/{cycles} 轮：正在重跑 Runner。")
        runner_result = _run_runner(
            instruction=instruction,
            initial_url=initial_url,
            provider=provider,
            model=model,
            case_id=case_id,
            source_case_id=source_case_id,
            generated_code_override=healer_result.healed_code,
            browser_headless=browser_headless,
            auto_heal_history=history,
        )

        if runner_result.success:
            history.append(f"第 {cycle} 轮修复后 Runner：PASS。")
            st.session_state.auto_heal_history = history
            steps.append(f"自动修复第 {cycle}/{cycles} 轮：Runner PASS，自动修复停止。")
            st.session_state.code_promotion_notice = (
                f"自动修复已应用 Healer 输出，并在第 {cycle} 轮通过 Runner。"
            )
            break

        history.append(
            f"第 {cycle} 轮修复后 Runner 仍失败：{runner_result.summary or runner_result.error}"
        )
        fingerprint = _runner_failure_fingerprint(runner_result)
        seen_failure_fingerprints[fingerprint] = seen_failure_fingerprints.get(fingerprint, 0) + 1
        history.append(f"第 {cycle} 轮失败指纹：{fingerprint}。")
        triage = _current_failure_triage()
        if triage:
            history.append(
                f"第 {cycle} 轮自动归因：{triage.category}；推荐动作："
                f"{triage.recommended_action}."
            )
        st.session_state.auto_heal_history = history
        st.session_state.failure_context = _failure_context_from_runner(
            runner_result,
            runner_run_dir=st.session_state.last_runner_run_dir,
            auto_heal_history=history,
        )
        if st.session_state.last_runner_run_dir:
            (Path(st.session_state.last_runner_run_dir) / "failure_context.md").write_text(
                redact_sensitive_text(st.session_state.failure_context).strip() + "\n",
                encoding="utf-8",
            )
        st.session_state._sync_failure_context_editor = True
        steps.append(
            f"自动修复第 {cycle}/{cycles} 轮：Runner 仍失败："
            f"{runner_result.summary or runner_result.error}"
        )
        if seen_failure_fingerprints[fingerprint] >= 2:
            steps.append(
                "自动修复停止：同一失败重复出现，系统已保留最新 Runner 证据并停止盲目重跑。"
            )
            st.session_state.code_promotion_notice = (
                "自动修复因同一失败重复出现而停止；最终报告已包含最新证据和失败归因。"
            )
            break
        if triage and not triage.healer_allowed:
            steps.append(
                "自动修复停止：最新 Runner 证据被归因为 Healer 范围之外的问题。"
                f"推荐动作：{triage.recommended_action}。"
            )
            st.session_state.code_promotion_notice = (
                f"自动归因建议执行 {triage.recommended_action}，而不是继续下一轮 Healer。"
            )
            break
        if cycle == cycles:
            st.session_state.code_promotion_notice = (
                f"自动修复已达到 {cycles} 轮上限；最终报告已保留最新 Runner 失败上下文。"
            )
        else:
            steps.append("自动修复会把最新 Runner 失败上下文继续反馈给 Healer。")

    st.session_state.auto_heal_steps = steps


def _run_recommended_failure_action(
    *,
    instruction: str,
    initial_url: str,
    provider: str,
    model: str,
    case_id: str,
    source_case_id: str = "",
) -> None:
    triage = _current_failure_triage()
    steps: list[str] = []
    st.session_state.auto_recovery_steps = steps

    if not triage:
        steps.append("还没有可用的自动归因。请先运行 Runner 收集失败证据。")
        return

    steps.append(
        f"自动恢复已选择动作 `{triage.recommended_action}`，"
        f"失败分类为 `{triage.category}`。"
    )

    if triage.is_environment_blocker:
        steps.append("已停止：这是环境或依赖阻塞。请在目标系统或 Playwright 依赖可用后重跑。")
        st.session_state.code_promotion_notice = triage.summary
        return

    if triage.recommended_owner == "auth_setup":
        steps.append(
            "已停止：需要先刷新认证或会话状态，生成代码才可信。"
            "请先运行认证设置，再使用自动恢复。"
        )
        st.session_state.code_promotion_notice = triage.summary
        return

    if triage.requires_codebase_change and not (triage.should_rerun_generator or triage.should_rerun_planner):
        steps.append(
            "已停止：归因识别到可复用 helper 或 Action DSL 能力缺口。"
            "这应该在 Agent 代码库中修复，而不是继续重写生成测试。"
        )
        st.session_state.code_promotion_notice = triage.summary
        return

    if triage.should_rerun_planner:
        steps.append("正在以探索模式重跑 Planner，以观察真实页面路径。")
        planner_result = _run_planner(
            instruction=instruction,
            initial_url=initial_url,
            provider=provider,
            model=model,
            browser_headless=st.session_state.planner_headless,
            explorer_enabled=True,
        )
        if not planner_result.success:
            steps.append(f"已停止：Planner 探索失败：{planner_result.error or planner_result.plan_markdown}")
            return
        st.session_state.plan_approved = True
        st.session_state.approved_plan_snapshot = st.session_state.plan_text
        steps.append("Planner 探索已产出新计划，自动恢复已为本次运行批准该计划。")

    if triage.should_rerun_generator or triage.should_rerun_planner:
        previous_live_verify = st.session_state.generator_live_verify_enabled
        st.session_state.generator_live_verify_enabled = True
        steps.append("正在开启动态验证并重跑 Generator。")
        generator_result = _run_generator(
            instruction=instruction,
            initial_url=initial_url,
            provider=provider,
            model=model,
            case_id=case_id,
        )
        st.session_state.generator_live_verify_enabled = previous_live_verify
        if not generator_result.success:
            steps.append(f"已停止：Generator 动态验证失败：{generator_result.error or generator_result.summary}")
            return
        steps.append("Generator 已产出动态验证后的代码；正在重跑 Runner。")
        runner_result = _run_runner(
            instruction=instruction,
            initial_url=initial_url,
            provider=provider,
            model=model,
            case_id=case_id,
            source_case_id=source_case_id,
            browser_headless=st.session_state.runner_headless,
        )
        if runner_result.success:
            steps.append("自动恢复成功：Runner PASS。")
        else:
            triage = _current_failure_triage()
            next_action = triage.recommended_action if triage else "未知"
            steps.append(f"自动恢复已重跑 Runner，但仍然失败。下一步推荐动作：{next_action}。")
        return

    if triage.healer_allowed:
        steps.append("归因判断该问题适合 Healer 修复，正在运行一轮受限 Healer 修复。")
        _run_auto_heal_loop(
            instruction=instruction,
            initial_url=initial_url,
            provider=provider,
            model=model,
            case_id=case_id,
            source_case_id=source_case_id,
            max_cycles=1,
            browser_headless=st.session_state.healer_headless,
        )
        steps.extend(st.session_state.auto_heal_steps)
        return

    steps.append(
        f"分阶段单步调试已记录恢复归因 `{triage.recommended_action}`；"
        "该入口不启动第二套恢复 Harness，生产级自动回退由 Full Auto 的 AgentService 闭环统一处理。"
    )


def _render_api_agent_workflow() -> None:
    st.subheader("API Agent 工作流")
    st.caption(
        "API Document Parser → API Planner → Karate Generator → 平台原生 Karate Runner → "
        "API Failure Analyzer。Agent 负责智能规划、生成和失败分析，不重复实现 API Runner。"
    )

    if "api_document_editor" not in st.session_state:
        st.session_state.api_document_editor = json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "Sample API", "version": "1.0.0"},
                "paths": {
                    "/health": {
                        "get": {
                            "operationId": "getHealth",
                            "responses": {
                                "200": {
                                    "description": "OK",
                                    "content": {
                                        "application/json": {
                                            "schema": {
                                                "type": "object",
                                                "properties": {"status": {"type": "string"}},
                                                "required": ["status"],
                                            }
                                        }
                                    },
                                }
                            },
                        }
                    }
                },
            },
            ensure_ascii=False,
            indent=2,
        )
    if "api_generated_source_editor" not in st.session_state:
        st.session_state.api_generated_source_editor = ""

    instruction = st.text_area(
        "API 测试目标（可选）",
        placeholder="例如：覆盖 GET /health 的正向、异常、边界和鉴权场景",
        key="api_instruction_editor",
        height=80,
    )
    operation_filter = st.text_input(
        "Operation ID 过滤（可选，逗号分隔）",
        key="api_operation_filter_editor",
    )
    operation_ids = [item.strip() for item in operation_filter.split(",") if item.strip()]

    parser_tab, planner_tab, generator_tab, analyzer_tab = st.tabs(
        [
            "1. API Document Parser",
            "2. API Planner",
            "3. Karate Generator",
            "4. API Failure Analyzer",
        ]
    )

    with parser_tab:
        document_text = st.text_area(
            "OpenAPI / Swagger 文档（JSON 或 YAML）",
            key="api_document_editor",
            height=360,
        )
        if st.button("解析 API 文档", type="primary", key="api_parse_button"):
            parsed = parse_api_document(document_text, operation_ids=operation_ids)
            st.session_state.api_parsed_result = parsed.model_dump()
        parsed_payload = st.session_state.get("api_parsed_result")
        if parsed_payload:
            if parsed_payload.get("success"):
                st.success(f"已提取 {len(parsed_payload.get('operations') or [])} 个 Endpoint。")
            else:
                st.error(
                    _format_agent_failure(
                        str(parsed_payload.get("error") or "API 文档解析失败。"),
                        failed_stage="API Document Parser",
                    )
                )
            st.json(parsed_payload)

    with planner_tab:
        st.write("API Planner 不调用浏览器，也不读取 UI Locator。")
        max_scenarios = int(
            st.number_input(
                "最大场景数",
                min_value=1,
                max_value=200,
                value=50,
                key="api_max_scenarios",
            )
        )
        if st.button("运行 API Planner", type="primary", key="api_planner_button"):
            plan = _run_async(
                Planner(APIPlanningStrategy()).run(
                    document=st.session_state.api_document_editor,
                    instruction=instruction,
                    operation_ids=operation_ids,
                    max_scenarios=max_scenarios,
                )
            )
            st.session_state.api_plan_result = plan.model_dump()
        plan_payload = st.session_state.get("api_plan_result")
        if plan_payload:
            if plan_payload.get("success"):
                st.success(str(plan_payload.get("summary") or "API Planner 已完成。"))
            else:
                st.error(
                    _format_agent_failure(
                        str(plan_payload.get("error") or "API Planner 失败。"),
                        failed_stage="API Planner",
                    )
                )
            st.json(plan_payload)

    with generator_tab:
        st.write("Karate Generator 输出平台原生 Karate DSL，不生成 Playwright TypeScript。")
        if st.button("运行 Karate Generator", type="primary", key="karate_generator_button"):
            plan_payload = st.session_state.get("api_plan_result") or {}
            generation = _run_async(
                Generator(KarateGenerationStrategy()).run(
                    plan=ApiPlanResult.model_validate(plan_payload),
                    suite_name=instruction.splitlines()[0][:160] or "Karate API tests",
                )
            )
            st.session_state.api_generation_result = generation.model_dump()
            if generation.source:
                st.session_state.api_generated_source_editor = generation.source
        generation_payload = st.session_state.get("api_generation_result")
        if generation_payload:
            if generation_payload.get("success"):
                st.success(str(generation_payload.get("summary") or "Karate Generator 已完成。"))
            else:
                st.error(
                    _format_agent_failure(
                        str(generation_payload.get("error") or "Karate Generator 失败。"),
                        failed_stage="Karate Generator",
                    )
                )
        st.text_area(
            "Karate .feature 源码",
            key="api_generated_source_editor",
            height=460,
        )
        st.info("执行、环境注入和报告由 agentic-test-platform 的原生 Karate Runner 负责。")

    with analyzer_tab:
        st.write("粘贴平台 Karate 运行报告 JSON 或日志，分析状态码、响应体、Schema、鉴权和服务异常。")
        report_text = st.text_area(
            "平台 Karate 运行报告 / 日志",
            key="api_failure_context_editor",
            height=220,
        )
        if st.button("运行 API Failure Analyzer", key="api_analyzer_button"):
            runner_payload: dict[str, Any] = {}
            raw_evidence = report_text
            try:
                parsed_report = json.loads(report_text) if report_text.strip() else {}
                if isinstance(parsed_report, dict):
                    candidate = parsed_report.get("run")
                    runner_payload = candidate if isinstance(candidate, dict) else parsed_report
                    raw_evidence = ""
            except json.JSONDecodeError:
                pass
            analysis = FailureAnalyzer(APIFailureAnalysisStrategy()).analyze(
                runner=runner_payload,
                stderr=raw_evidence,
            )
            st.session_state.api_failure_analysis = analysis.model_dump()
        if st.session_state.get("api_failure_analysis"):
            st.json(st.session_state.api_failure_analysis)


def main() -> None:
    st.set_page_config(page_title="AI Agent自动化测试系统", page_icon="T", layout="wide")
    _init_state()
    _sync_editors_from_state()

    st.title("AI Agent自动化测试系统")
    selected_provider, selected_model = _provider_sidebar()
    workflow_family = st.radio(
        "工作流类型",
        options=["ui", "api"],
        format_func=lambda value: "UI Agent 工作流" if value == "ui" else "API Agent 工作流",
        horizontal=True,
        key="workflow_family",
    )
    if workflow_family == "api":
        _render_api_agent_workflow()
        return

    if st.session_state.pending_instruction_editor_value:
        st.session_state.instruction_editor = st.session_state.pending_instruction_editor_value
        st.session_state.active_case_instruction = st.session_state.pending_instruction_editor_value
        st.session_state.pending_instruction_editor_value = ""

    initial_url = st.text_input(
        "目标 URL",
        value=DEFAULT_TARGET_URL,
        placeholder="https://example.com",
    )
    instruction = st.text_area(
        "测试需求",
        height=110,
        key="instruction_editor",
    )
    st.session_state.active_case_instruction = instruction
    active_instruction = st.session_state.active_case_instruction
    if st.session_state.get("active_architect_draft_id") and not _active_draft_matches_instruction(active_instruction):
        _clear_active_architect_draft_link()
    if st.session_state.get("active_architect_route_id") and not _active_route_matches_instruction(active_instruction):
        _clear_active_architect_route_link()

    active_route_loaded = bool(
        st.session_state.get("active_architect_route_id")
        and _active_route_matches_instruction(active_instruction)
    )
    active_draft_loaded = bool(
        st.session_state.get("active_architect_draft_id")
        and _active_draft_matches_instruction(active_instruction)
    )
    active_draft_reusable_route = _active_draft_covered_route() if active_draft_loaded else None
    if active_route_loaded or active_draft_loaded:
        st.info(f"已加载目标：{st.session_state.get('active_architect_loaded_label') or active_instruction[:120]}")
    else:
        st.caption("已加载目标：手动测试目标（当前没有激活的 Architect 草案/路径）。")
    selected_asset_ids = _selected_route_asset_ids()
    architect_asset_ids = _active_architect_route_asset_ids()
    active_asset_ids = _active_route_asset_ids()
    st.caption("前置节点复用由测试平台用例图提供；Agent 不读取本地复用资产。")
    if active_asset_ids:
        st.info(f"当前生效的全局节点流程：{_route_asset_chain_label(active_asset_ids)}")
    elif selected_asset_ids:
        st.warning("已选择全局节点流程，但当前复用策略不会注入它。切换到“全局节点流程”或“自动选择”后才会生效。")

    case_artifact = _sync_case_from_inputs(
        initial_url,
        active_instruction,
        preserve_current_assets=active_route_loaded
        or bool(active_draft_reusable_route)
        or bool(architect_asset_ids)
        or bool(selected_asset_ids),
    )
    _ensure_active_route_asset_artifacts_loaded(
        instruction=active_instruction,
        initial_url=initial_url,
    )
    selected_asset_ids = _selected_route_asset_ids()
    architect_asset_ids = _active_architect_route_asset_ids()
    active_asset_ids = _active_route_asset_ids()
    active_route = _active_route() if active_route_loaded else None
    active_run_case_id = active_route.route_id if active_route else case_artifact.case_id

    suite_for_nav = _suite_from_state()
    active_stage = _render_workflow_nav(suite=suite_for_nav, active_instruction=active_instruction)
    _render_floating_workflow_switcher(active_stage)

    if active_route_loaded:
        st.caption("共享路径验证会跳过普通用例缓存；路径 plan/code 保存在草案套件中。")
    elif active_draft_reusable_route:
        st.caption(
            f"用例缓存正在保留覆盖路径 {active_draft_reusable_route.route_id} 的资产；"
            "如果需要为这条草案生成独立用例产物，请重新运行 Runner。"
        )
    else:
        _render_case_cache(
            artifact=case_artifact,
            initial_url=initial_url,
            instruction=active_instruction,
            provider=selected_provider,
            model=selected_model,
        )

    if active_stage == "auto":
        _render_auto_agent_tab(
            initial_url=initial_url,
            instruction=active_instruction,
            provider=selected_provider,
            model=selected_model,
        )

    if active_stage == "architect":
        _render_architect_tab(
            initial_url=initial_url,
            instruction=active_instruction,
            provider=selected_provider,
            model=selected_model,
        )

    if active_stage == "planner":
        st.subheader("Planner")
        st.write(
            "使用 Playwright MCP 探索目标站点，并生成 Markdown 测试计划。"
            "探索模式可以使用提供的凭据登录，并在写计划前访问安全、非破坏性的页面。"
        )
        route_setup_chain = _active_route_setup_routes()
        selected_asset_ids = _active_route_asset_ids()
        if selected_asset_ids:
            if _selected_route_asset_action_dsl():
                st.info(
                    f"Planner 会把全局节点资产链作为已验证前置条件，不再重放或探索这段登录/门户路径：{_route_asset_chain_label(selected_asset_ids)}。"
                    "Generator/Runner 会直接把这些资产的 Action DSL 拼接到当前用例前面。"
                )
            else:
                st.warning(
                    f"Planner 只能把全局节点资产链作为文字上下文，尚不能重放其前置动作：{_route_asset_chain_label(selected_asset_ids)}。"
                )
        if route_setup_chain:
            st.info(f"这条共享路径依赖链：{_route_chain_label(route_setup_chain)}。Planner 只把它当作前置上下文；Generator/Runner 负责拼接可用的 Runner 通过 DSL。")
        draft_setup_chain = _active_draft_setup_routes()
        if draft_setup_chain:
            st.info(f"这个用例依赖共享路径链：{_route_chain_label(draft_setup_chain)}。Planner 不再重新探索前置路径，只规划当前用例末端动作。")
        draft_dependency_chain = _active_draft_dependency_chain()
        if draft_dependency_chain:
            st.info(f"这个用例依赖前置用例链：{_draft_dependency_chain_label(draft_dependency_chain)}。Planner 会把前置用例作为数据/状态上下文。")
        planner_col, revise_col, approve_col = st.columns([1, 1, 1])
        with planner_col:
            if st.button("运行 Planner", type="primary"):
                _update_plan_text_from_editor()
                with st.spinner("Planner 正在观察目标站点..."):
                    _run_planner(
                        instruction=active_instruction,
                        initial_url=initial_url,
                        provider=selected_provider,
                        model=selected_model,
                        browser_headless=st.session_state.planner_headless,
                        explorer_enabled=st.session_state.planner_explorer_enabled,
                    )
                st.rerun()
        with revise_col:
            revision_feedback = st.text_input("要求 Planner 修改计划", placeholder="例如：增加边界场景和反向场景")
            if st.button("修改计划"):
                _update_plan_text_from_editor()
                with st.spinner("Planner 正在根据反馈修改计划..."):
                    _run_planner(
                        instruction=active_instruction,
                        initial_url=initial_url,
                        provider=selected_provider,
                        model=selected_model,
                        revision_feedback=revision_feedback,
                        browser_headless=st.session_state.planner_headless,
                        explorer_enabled=st.session_state.planner_explorer_enabled,
                    )
                st.rerun()
        with approve_col:
            if st.button("批准当前计划"):
                _update_plan_text_from_editor()
                current_plan_text = _plan_text_input_value()
                st.session_state.plan_text = current_plan_text
                st.session_state.plan_approved = True
                st.session_state.approved_plan_snapshot = current_plan_text
                st.session_state.case_notice = "计划已批准。请运行 Generator 和 Runner；Runner PASS 后可以保存。"
                if current_plan_text.strip():
                    if _active_route_matches_instruction(active_instruction):
                        _mark_active_architect_route_status(
                            "planned",
                            instruction=active_instruction,
                            plan_markdown=current_plan_text,
                        )
                    else:
                        _mark_active_architect_draft_status("planned", instruction=active_instruction)

        st.text_area(
            "计划草稿",
            height=420,
            key="plan_text_editor",
            on_change=_update_plan_text_from_editor,
            help="批准前可以在这里手动编辑计划。",
        )
        st.caption(f"计划已批准：{st.session_state.plan_approved}")
        if st.session_state.get("planner_confidence") == "partial" and st.session_state.plan_text.strip():
            st.warning(
                "Planner 自动扩大探索范围后仍遇到超时，系统已经保存可编辑的部分计划草稿。"
                "该草稿不会因切换阶段而丢失；后续 Generator/Runner 会继续使用自动恢复能力补全验证。"
            )
        elif st.session_state.get("planner_recovery_used") and st.session_state.plan_text.strip():
            st.info("Planner 首次探索超时后已自动重试，并成功保存恢复后的计划草稿。")
        if st.session_state.planner_error:
            st.warning(_format_agent_failure(st.session_state.planner_error, failed_stage="Planner"))
        _render_steps("Planner 步骤：", st.session_state.planner_steps)
        if st.session_state.planner_tools:
            st.caption(f"Planner 已连接 Playwright MCP：{st.session_state.planner_connected}")
            st.code("\n".join(st.session_state.planner_tools), language="text")

    if active_stage == "generator":
        st.subheader("Generator")
        st.write("根据已批准计划生成符合 schema 的 Action DSL，以及基于 helper 的 Playwright Test 代码。")
        dependency_block_reason = _active_work_missing_dependency_message()
        selected_asset_ids = _active_route_asset_ids()
        if selected_asset_ids and _selected_route_asset_action_dsl():
            st.info(f"Generator 会前置复用全局节点资产链：{_route_asset_chain_label(selected_asset_ids)}。")
        route_setup_chain = _active_route_setup_routes()
        if route_setup_chain and not _active_route_setup_action_dsl():
            st.warning(
                f"这条共享路径依赖链 {_route_chain_label(route_setup_chain)} 尚未全部具备 Runner 通过的 Action DSL。"
                "请先按顺序验证缺失路径。"
            )
        elif route_setup_chain:
            st.info(f"Generator 会前置复用 Runner 已通过的共享路径链：{_route_chain_label(route_setup_chain)}。")
        draft_setup_chain = _active_draft_setup_routes()
        if draft_setup_chain and not _active_draft_setup_action_dsl():
            st.warning(
                f"这个用例依赖路径链 {_route_chain_label(draft_setup_chain)} 尚未全部具备 Runner 通过的 Action DSL。"
                "请先验证缺失路径，否则 Generator 只会生成用例末端代码。"
            )
        elif draft_setup_chain:
            st.info(f"Generator 会前置复用 Runner 已通过的共享路径链：{_route_chain_label(draft_setup_chain)}。")
        draft_dependency_chain = _active_draft_dependency_chain()
        if draft_dependency_chain:
            st.info(f"Generator 会把前置用例链作为已完成业务前置条件：{_draft_dependency_chain_label(draft_dependency_chain)}。")
        if st.session_state.generator_live_verify_enabled:
            st.info(
                "Generator 动态验证已开启：生成的 spec 会在交给 Runner 前先运行一次；"
                "如果验证失败，会尝试一次聚焦的 DSL 修复。"
            )
        current_plan_text = _plan_text_input_value()
        if current_plan_text.strip():
            st.session_state.plan_text = current_plan_text

        approval_blocked = (
            st.session_state.require_approval
            and not st.session_state.plan_approved
            and not st.session_state.get("max_permission_mode")
        )
        generator_blocked = approval_blocked
        if dependency_block_reason:
            generator_blocked = True
            st.warning(dependency_block_reason)
        if approval_blocked:
            st.warning("请先批准计划，或关闭人工批准要求。")
        if st.button("运行 Generator", type="primary", disabled=generator_blocked):
            _update_plan_text_from_editor()
            with st.spinner("Generator 正在生成 Action DSL 和确定性的 Playwright Test 代码..."):
                generator_result = _run_generator(
                    instruction=active_instruction,
                    initial_url=initial_url,
                    provider=selected_provider,
                    model=selected_model,
                    case_id=active_run_case_id,
                )
                if generator_result.code:
                    _clear_current_runner_result()
                    st.session_state.case_notice = "生成代码已准备好。请先成功运行 Runner，再保存该用例。"
            st.rerun()
        editor_generated_code = st.text_area(
            "生成的 Playwright Test 代码",
            height=420,
            key="generated_code_editor",
            on_change=_update_generated_code_from_editor,
            help="发送给 Healer 前，可以在这里手动编辑代码。",
        )
        current_generated_code = str(editor_generated_code or st.session_state.generated_code).strip()
        if current_generated_code:
            st.success("生成的 Playwright Test 代码已可交给 Runner。")
            st.caption(f"Runner 将优先使用当前编辑器代码：{len(current_generated_code)} 字符。")
            with st.expander("生成代码预览"):
                st.code(current_generated_code, language="typescript")
        elif st.session_state.generator_action_dsl:
            st.warning("Action DSL 已存在，但生成的 Playwright 代码为空。请重新运行 Generator。")
        if st.session_state.generator_error:
            st.warning(_format_agent_failure(st.session_state.generator_error, failed_stage="Generator"))
        if st.session_state.code_promotion_notice:
            st.info(st.session_state.code_promotion_notice)
        if st.session_state.reuse_summary:
            _render_reuse_summary()
        if st.session_state.generator_action_dsl:
            with st.expander("已验证的 Action DSL", expanded=True):
                st.code(st.session_state.generator_action_dsl, language="json")
        if st.session_state.generator_locator_decisions or st.session_state.generator_assertion_checks:
            with st.expander("Generator 审计信息"):
                if st.session_state.generator_locator_decisions:
                    _render_steps("定位决策：", st.session_state.generator_locator_decisions)
                if st.session_state.generator_assertion_checks:
                    _render_steps("断言检查：", st.session_state.generator_assertion_checks)
        if st.session_state.generator_output:
            with st.expander("Generator 原始输出"):
                st.markdown(st.session_state.generator_output)
        _render_steps("Generator 步骤：", st.session_state.generator_steps)

    if active_stage == "runner":
        st.subheader("Runner")
        st.write(
            "在不调用 LLM、不调用 MCP 的情况下运行生成的 Playwright Test 文件。"
            "Runner 结果是最终 PASS/FAIL 来源。"
        )
        _render_recent_runner_reports(initial_url=initial_url)
        runner_blocked = (
            st.session_state.require_approval
            and not st.session_state.plan_approved
            and not st.session_state.get("max_permission_mode")
        )
        dependency_block_reason = _active_work_missing_dependency_message()
        if dependency_block_reason:
            runner_blocked = True
            st.warning(dependency_block_reason)
        manual_runner_code = _manual_generated_code_override_value(
            case_id=active_run_case_id,
            instruction=active_instruction,
        ).strip()
        current_runner_code = manual_runner_code or _generated_code_input_value().strip()
        if not current_runner_code and st.session_state.generator_action_dsl.strip():
            try:
                current_runner_code = normalize_generated_code_for_runner(
                    _render_generated_code_from_action_dsl(
                        instruction=active_instruction,
                        initial_url=initial_url,
                    )
                ).strip()
            except Exception:
                current_runner_code = ""
        if not current_runner_code:
            runner_blocked = True
            st.warning("运行 Runner 前，请先生成或粘贴基于 helper 的 Playwright Test 代码。")
        elif runner_blocked:
            st.warning("请先批准计划，或关闭人工批准要求。")
        else:
            code_source_label = "手动编辑器快照" if manual_runner_code else "当前生成代码"
            st.caption(f"Runner 本次将执行：{code_source_label}，{len(current_runner_code)} 字符。")
        if st.button("运行 Runner", type="primary", disabled=runner_blocked):
            _update_plan_text_from_editor()
            runner_code = (
                _manual_generated_code_override_value(
                    case_id=active_run_case_id,
                    instruction=active_instruction,
                ).strip()
                or _generated_code_input_value().strip()
                or current_runner_code
            )
            with st.spinner("Runner 正在执行 Playwright Test..."):
                _run_runner(
                    instruction=active_instruction,
                    initial_url=initial_url,
                    provider=selected_provider,
                    model=selected_model,
                    case_id=active_run_case_id,
                    source_case_id=st.session_state.case_loaded_id,
                    generated_code_override=runner_code,
                    browser_headless=st.session_state.runner_headless,
                )
            st.rerun()
        _render_runner_result()
        _render_save_runner_pass_as_route_asset(
            initial_url=initial_url,
            instruction=active_instruction,
            case_id=active_run_case_id,
        )
        recovery_blocked = bool(st.session_state.runner_success) or not st.session_state.failure_triage_category
        if st.button("运行推荐恢复", disabled=recovery_blocked):
            with st.spinner("自动恢复正在按归因建议执行..."):
                _run_recommended_failure_action(
                    instruction=active_instruction,
                    initial_url=initial_url,
                    provider=selected_provider,
                    model=selected_model,
                    case_id=active_run_case_id,
                    source_case_id=st.session_state.case_loaded_id,
                )
            st.rerun()
        if st.session_state.auto_recovery_steps:
            _render_steps("自动恢复：", st.session_state.auto_recovery_steps)

    if active_stage == "healer":
        st.subheader("Healer")
        st.write("根据 Runner 证据或人工评审意见，修复或加固基于 helper 的 Playwright Test 代码。")
        auto_col, cycles_col = st.columns([2, 1])
        with auto_col:
            st.checkbox(
                "自动应用 Healer 输出并重跑 Runner",
                key="auto_heal_enabled",
                help=(
                    "开启后，Healer 会自动应用修复后的代码并重跑 Runner。"
                    "如果 Runner 仍失败，会把最新证据继续反馈给 Healer 进入下一轮。"
                ),
            )
        with cycles_col:
            st.number_input(
                "最大轮次",
                min_value=1,
                max_value=5,
                step=1,
                key="auto_heal_max_cycles",
                disabled=not st.session_state.auto_heal_enabled,
            )
        if st.session_state.auto_heal_enabled:
            st.warning(
                "自动修复可能多次重跑浏览器测试。对于会新增、删除或提交数据的测试，请谨慎使用。"
            )
        st.text_area(
            "失败上下文 / 人工评审备注",
            height=140,
            key="failure_context_editor",
            on_change=_update_failure_context_from_editor,
            placeholder="可粘贴或使用 Runner stdout/stderr、断言错误、不稳定定位说明或评审反馈。",
        )
        if st.button("运行 Healer", type="primary"):
            _update_plan_text_from_editor()
            _update_generated_code_from_editor()
            _update_failure_context_from_editor()
            if st.session_state.auto_heal_enabled:
                with st.spinner("自动修复正在修复、应用并重跑 Runner..."):
                    _run_auto_heal_loop(
                        instruction=active_instruction,
                        initial_url=initial_url,
                        provider=selected_provider,
                        model=selected_model,
                        case_id=active_run_case_id,
                        source_case_id=st.session_state.case_loaded_id,
                        max_cycles=int(st.session_state.auto_heal_max_cycles),
                        browser_headless=st.session_state.healer_headless,
                    )
            else:
                with st.spinner("Healer 正在修复生成的测试代码..."):
                    _run_healer(
                        instruction=active_instruction,
                        initial_url=initial_url,
                        provider=selected_provider,
                        model=selected_model,
                        case_id=active_run_case_id,
                        source_case_id=st.session_state.case_loaded_id,
                    )
            st.rerun()
        st.text_area(
            "Healer 输出的 Playwright Test 代码",
            height=420,
            key="healed_code_editor",
            on_change=_update_healed_code_from_editor,
        )
        healed_code_available = bool(
            st.session_state.get("healed_code_editor", st.session_state.healed_code).strip()
        )
        if st.button("将 Healer 输出作为 Generator 代码", disabled=not healed_code_available):
            if _promote_healed_code_to_generated():
                st.rerun()
        if st.session_state.code_promotion_notice:
            st.success(st.session_state.code_promotion_notice + " 请再次运行 Runner 验证。")
        if st.session_state.healer_summary:
            st.info(st.session_state.healer_summary)
        if st.session_state.healer_diagnosis:
            st.markdown("**Healer 诊断**")
            st.write(st.session_state.healer_diagnosis)
        if st.session_state.healer_change_summary:
            st.markdown("**Healer 修复摘要**")
            st.write(st.session_state.healer_change_summary)
        if st.session_state.healer_error:
            st.warning(_format_agent_failure(st.session_state.healer_error, failed_stage="Healer"))
        if st.session_state.last_healer_run_dir:
            st.caption(f"Healer 运行产物：{st.session_state.last_healer_run_dir}")
        if st.session_state.healer_output:
            with st.expander("Healer 原始输出"):
                st.markdown(st.session_state.healer_output)
        if st.session_state.auto_heal_steps:
            _render_steps("自动修复循环：", st.session_state.auto_heal_steps)
        _render_steps("Healer 步骤：", st.session_state.healer_steps)

    _save_user_preferences()


if __name__ == "__main__":
    main()
