"""MCP server adapter for the UI-independent Agent service layer.

Run locally with:
    python -m agent.mcp_server

The adapter intentionally contains no Streamlit imports. Tool functions convert
MCP inputs into service requests and delegate all Agent work to AgentService.
"""

from __future__ import annotations

import hmac
import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv


# Deployment-sensitive path constants are initialized while importing the
# service layer. Load the Agent configuration first so AGENT_RUNTIME_ROOT and
# other bootstrap settings are effective for the MCP process.
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP

from .service import get_default_service
from .service_schemas import (
    ApiAutoRequest,
    ApiDocumentParserRequest,
    ApiFailureAnalyzerRequest,
    ApiPlannerRequest,
    ArchitectRequest,
    FullAgentContinueRequest,
    FullAgentRunRequest,
    KarateGeneratorRequest,
    GeneratorRequest,
    HealerRequest,
    PlatformBatchCase,
    PlatformBatchRunRequest,
    PlannerRequest,
    RouteAssetArtifactsRequest,
    RouteAssetSaveRequest,
    RunnerRequest,
    SaveGeneratedCodeRequest,
    SavePlanRequest,
    SuiteApprovalRequest,
    SuiteItemPatchRequest,
    SuiteRunRequest,
    SuiteUpdateRequest,
)


class _ConfiguredBearerTokenVerifier:
    def __init__(self, client_tokens: dict[str, str]) -> None:
        self._client_tokens = dict(client_tokens)

    async def verify_token(self, token: str) -> AccessToken | None:
        for client_id, expected_token in self._client_tokens.items():
            if hmac.compare_digest(token, expected_token):
                return AccessToken(
                    token=token,
                    client_id=client_id,
                    scopes=["agent:execute"],
                )
        return None


def _configured_mcp_client_tokens() -> dict[str, str]:
    configured: dict[str, str] = {}
    raw = os.getenv("AGENT_MCP_CLIENT_TOKENS_JSON", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("AGENT_MCP_CLIENT_TOKENS_JSON must be a JSON object.") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError("AGENT_MCP_CLIENT_TOKENS_JSON must be a JSON object.")
        configured = {
            str(client_id): str(token)
            for client_id, token in parsed.items()
            if str(client_id).strip() and str(token)
        }
    legacy_token = os.getenv("AGENT_MCP_AUTH_TOKEN", "").strip()
    if legacy_token:
        configured.setdefault("agentic-test-platform", legacy_token)
    return configured


def _mcp_transport() -> str:
    configured = os.getenv("AGENT_MCP_TRANSPORT", "stdio").strip().lower()
    if configured in {"http", "streamable_http", "streamable-http"}:
        return "streamable-http"
    if configured == "stdio":
        return "stdio"
    raise RuntimeError("AGENT_MCP_TRANSPORT must be stdio or streamable-http.")


def _authorized_platform_target_id(requested_target_id: str) -> str:
    """Bind an authenticated remote client to its registered platform target.

    ``AGENT_MCP_CLIENT_TOKENS_JSON`` uses the same key as
    ``AGENT_PLATFORM_TARGETS_JSON``. Stdio/local calls have no bearer context
    and retain the existing explicit-target behavior.
    """
    requested = requested_target_id.strip()
    access_token = get_access_token()
    if access_token is None:
        return requested
    client_id = str(access_token.client_id or "").strip()
    if not client_id:
        raise PermissionError("Authenticated MCP client has no client_id.")
    if requested and requested != client_id:
        raise PermissionError(
            "Authenticated MCP client cannot access a different platform_target_id."
        )
    return client_id


def _authenticated_client_id() -> str:
    access_token = get_access_token()
    if access_token is None:
        return ""
    client_id = str(access_token.client_id or "").strip()
    if not client_id:
        raise PermissionError("Authenticated MCP client has no client_id.")
    return client_id


def _remote_platform_only_enabled() -> bool:
    return os.getenv("AGENT_MCP_REMOTE_PLATFORM_ONLY", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _require_local_or_extended_remote_access(tool_name: str) -> None:
    if _remote_platform_only_enabled() and _authenticated_client_id():
        raise PermissionError(
            f"{tool_name} is unavailable to remote platform clients; "
            "use start_platform_batch_auto and platform-owned data instead."
        )


def _create_mcp() -> FastMCP:
    instructions = (
        "UI-independent staged web test Agent engine. "
        "For the external test platform, prefer start_platform_batch_auto, then poll get_job_status. "
        "The Agent reads platform credentials only during execution and archives final code/results on the platform."
    )
    if _mcp_transport() == "stdio":
        return FastMCP("web-test-agent-engine", instructions=instructions)

    host = os.getenv("AGENT_MCP_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.getenv("AGENT_MCP_PORT", "8000"))
    path = os.getenv("AGENT_MCP_PATH", "/mcp").strip() or "/mcp"
    if not path.startswith("/"):
        path = f"/{path}"
    client_tokens = _configured_mcp_client_tokens()
    public_url = os.getenv("AGENT_MCP_PUBLIC_URL", "").strip().rstrip("/")
    is_loopback = host in {"127.0.0.1", "localhost", "::1"}
    if not is_loopback and not client_tokens:
        raise RuntimeError(
            "Remote MCP binding requires AGENT_MCP_CLIENT_TOKENS_JSON or AGENT_MCP_AUTH_TOKEN."
        )
    if client_tokens and not public_url:
        raise RuntimeError("Bearer-authenticated MCP requires AGENT_MCP_PUBLIC_URL.")
    if (
        not is_loopback
        and not public_url.lower().startswith("https://")
        and os.getenv("AGENT_ALLOW_INSECURE_MCP_HTTP", "").strip().lower() not in {"1", "true", "yes", "on"}
    ):
        raise RuntimeError(
            "Remote MCP requires an HTTPS AGENT_MCP_PUBLIC_URL. "
            "Set AGENT_ALLOW_INSECURE_MCP_HTTP=true only for an isolated trusted LAN."
        )

    auth = None
    verifier = None
    if client_tokens:
        resource_url = f"{public_url}{path}"
        auth = AuthSettings(
            issuer_url=public_url,
            resource_server_url=resource_url,
            required_scopes=["agent:execute"],
        )
        verifier = _ConfiguredBearerTokenVerifier(client_tokens)
    return FastMCP(
        "web-test-agent-engine",
        instructions=instructions,
        host=host,
        port=port,
        streamable_http_path=path,
        stateless_http=True,
        json_response=True,
        auth=auth,
        token_verifier=verifier,
    )


mcp = _create_mcp()


def _dump(value: Any) -> dict[str, Any]:
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if isinstance(value, dict):
        return value
    return {"value": value}


@mcp.tool(description="Return deployment-safe Agent MCP capabilities without exposing configuration secrets.")
def get_agent_health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "web-test-agent-engine",
        "transport": _mcp_transport(),
        "capabilities": {
            "platform_batch_auto": True,
            "platform_case_split": True,
            "api_document_parser": True,
            "api_planner": True,
            "karate_generator": True,
            "api_failure_analyzer": True,
            "platform_native_karate_runner": True,
            "platform_runtime_credentials": True,
            "platform_native_report_delivery": True,
            "self_contained_playwright_source": True,
            "tenant_bound_platform_targets": True,
            "tenant_bound_jobs": True,
            "remote_platform_only": _remote_platform_only_enabled(),
            "configurable_runtime_root": True,
            "restart_interrupted_job_recovery": True,
            "job_cancellation": True,
            "llm_provider_failover": any(
                os.getenv(name, "").strip()
                for name in (
                    "AGENT_LLM_FAILOVER_PROVIDERS",
                    "ARCHITECT_LLM_FAILOVER_PROVIDERS",
                    "PLANNER_LLM_FAILOVER_PROVIDERS",
                    "GENERATOR_LLM_FAILOVER_PROVIDERS",
                    "HEALER_LLM_FAILOVER_PROVIDERS",
                )
            ),
        },
    }


@mcp.tool(
    description=(
        "Start the Architect Agent. It splits a broad requirement into suite drafts, "
        "route fragments, dependencies, and case candidates. Returns job_id."
    )
)
def run_architect(
    instruction: str,
    initial_url: str | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    case_id: str = "",
    suite_id: str = "",
    suite_item_id: str = "",
    platform_project_id: str = "",
    platform_suite_id: str = "",
    platform_case_id: str = "",
    max_drafts: int | None = None,
    max_permission_mode: bool | None = None,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("run_architect")
    return _dump(
        get_default_service().start_architect(
            ArchitectRequest(
                instruction=instruction,
                initial_url=initial_url,
                llm_provider=llm_provider,
                llm_model=llm_model,
                case_id=case_id,
                suite_id=suite_id,
                suite_item_id=suite_item_id,
                platform_project_id=platform_project_id,
                platform_suite_id=platform_suite_id,
                platform_case_id=platform_case_id,
                max_drafts=max_drafts,
                max_permission_mode=max_permission_mode,
            )
        )
    )


@mcp.tool(
    description=(
        "Start a platform-owned Architect-only case split. The selected environment URL is used "
        "as non-secret context; account credentials are never sent to Architect. Returns job_id; "
        "poll get_job_status for editable suite.drafts. Each draft preserves legacy planning fields "
        "and also exposes canonical name, description, precondition, and steps with action/expectedResult."
    )
)
def start_platform_architect(
    instruction: str,
    initial_url: str,
    platform_project_id: str,
    platform_target_id: str = "",
    platform_environment_id: str = "",
    platform_account_id: str = "",
    llm_provider: str | None = None,
    llm_model: str | None = None,
    max_drafts: int | None = None,
    max_permission_mode: bool | None = None,
    browser_discovery_required: bool = True,
) -> dict[str, Any]:
    platform_target_id = _authorized_platform_target_id(platform_target_id)
    return _dump(
        get_default_service().start_architect(
            ArchitectRequest(
                instruction=instruction,
                initial_url=initial_url,
                llm_provider=llm_provider,
                llm_model=llm_model,
                platform_project_id=platform_project_id,
                platform_target_id=platform_target_id,
                platform_environment_id=platform_environment_id,
                platform_account_id=platform_account_id,
                max_drafts=max_drafts,
                max_permission_mode=max_permission_mode,
                isolated_context=True,
                browser_discovery_required=browser_discovery_required,
            ),
            owner_client_id=_authenticated_client_id(),
            artifact_refs={
                "platform_target_id": platform_target_id,
                "platform_project_id": platform_project_id,
                "platform_environment_id": platform_environment_id,
                "platform_account_id": platform_account_id,
                "platform_case_split": True,
                "browser_discovery_required": browser_discovery_required,
            },
        )
    )


@mcp.tool(
    description=(
        "Start the Planner Agent for one route or case using explicit platform context. "
        "Returns job_id; poll get_job_status and get_case_state for the plan."
    )
)
def run_planner(
    instruction: str,
    initial_url: str | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    case_id: str = "",
    suite_id: str = "",
    suite_item_id: str = "",
    platform_project_id: str = "",
    platform_suite_id: str = "",
    platform_case_id: str = "",
    existing_plan: str = "",
    revision_feedback: str = "",
    browser_headless: bool | None = None,
    explorer_enabled: bool = True,
    prepared_case_context: str = "",
    setup_action_dsl: str = "",
    resolve_route_assets: bool = False,
    allow_setup_failure_reexplore: bool = True,
    allow_planner_recovery_fallback: bool = False,
    max_permission_mode: bool | None = None,
    allow_security_challenges: bool | None = None,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("run_planner")
    return _dump(
        get_default_service().start_planner(
            PlannerRequest(
                instruction=instruction,
                initial_url=initial_url,
                llm_provider=llm_provider,
                llm_model=llm_model,
                case_id=case_id,
                suite_id=suite_id,
                suite_item_id=suite_item_id,
                platform_project_id=platform_project_id,
                platform_suite_id=platform_suite_id,
                platform_case_id=platform_case_id,
                existing_plan=existing_plan,
                revision_feedback=revision_feedback,
                browser_headless=browser_headless,
                explorer_enabled=explorer_enabled,
                prepared_case_context=prepared_case_context,
                setup_action_dsl=setup_action_dsl,
                resolve_route_assets=resolve_route_assets,
                allow_setup_failure_reexplore=allow_setup_failure_reexplore,
                allow_planner_recovery_fallback=allow_planner_recovery_fallback,
                max_permission_mode=max_permission_mode,
                allow_security_challenges=allow_security_challenges,
            )
        )
    )


@mcp.tool(description="Persist a platform-edited Planner Markdown plan into Agent case state.")
def save_plan(
    plan_markdown: str,
    case_id: str = "",
    instruction: str = "",
    initial_url: str | None = None,
    platform_project_id: str = "",
    platform_suite_id: str = "",
    platform_case_id: str = "",
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("save_plan")
    return _dump(
        get_default_service().save_plan(
            SavePlanRequest(
                plan_markdown=plan_markdown,
                case_id=case_id,
                instruction=instruction,
                initial_url=initial_url,
                platform_project_id=platform_project_id,
                platform_suite_id=platform_suite_id,
                platform_case_id=platform_case_id,
            )
        )
    )


@mcp.tool(
    description=(
        "Start the Generator Agent from an approved plan. It creates Action DSL and "
        "helper-based Playwright code using the approved plan and optional platform "
        "generation_context. Returns job_id."
    )
)
def run_generator(
    instruction: str,
    initial_url: str | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    case_id: str = "",
    suite_id: str = "",
    suite_item_id: str = "",
    platform_project_id: str = "",
    platform_suite_id: str = "",
    platform_case_id: str = "",
    platform_scenario_id: str = "",
    platform_writeback_case_id: str = "",
    platform_writeback_enabled: bool = False,
    approved_plan: str = "",
    verify_with_runner: bool = False,
    browser_headless: bool | None = None,
    setup_action_dsl: str = "",
    setup_context: str = "",
    resolve_route_assets: bool = False,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("run_generator")
    return _dump(
        get_default_service().start_generator(
            GeneratorRequest(
                instruction=instruction,
                initial_url=initial_url,
                llm_provider=llm_provider,
                llm_model=llm_model,
                case_id=case_id,
                suite_id=suite_id,
                suite_item_id=suite_item_id,
                platform_project_id=platform_project_id,
                platform_suite_id=platform_suite_id,
                platform_case_id=platform_case_id,
                platform_scenario_id=platform_scenario_id,
                platform_writeback_case_id=platform_writeback_case_id,
                platform_writeback_enabled=platform_writeback_enabled,
                approved_plan=approved_plan,
                verify_with_runner=verify_with_runner,
                browser_headless=browser_headless,
                setup_action_dsl=setup_action_dsl,
                setup_context=setup_context,
                resolve_route_assets=resolve_route_assets,
            )
        )
    )


@mcp.tool(description="Persist platform-edited Action DSL or generated Playwright code into Agent case state.")
def save_generated_code(
    generated_code: str,
    case_id: str = "",
    instruction: str = "",
    initial_url: str | None = None,
    action_dsl: str = "",
    platform_project_id: str = "",
    platform_suite_id: str = "",
    platform_case_id: str = "",
    platform_writeback_case_id: str = "",
    platform_writeback_enabled: bool = False,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("save_generated_code")
    return _dump(
        get_default_service().save_generated_code(
            SaveGeneratedCodeRequest(
                generated_code=generated_code,
                case_id=case_id,
                instruction=instruction,
                initial_url=initial_url,
                action_dsl=action_dsl,
                platform_project_id=platform_project_id,
                platform_suite_id=platform_suite_id,
                platform_case_id=platform_case_id,
                platform_writeback_case_id=platform_writeback_case_id,
                platform_writeback_enabled=platform_writeback_enabled,
            )
        )
    )


@mcp.tool(
    description=(
        "Start Runner for one generated case. Runner executes Playwright Test without "
        "LLM or MCP and returns PASS/FAIL artifacts through job status/report tools."
    )
)
def start_case_run(
    instruction: str,
    initial_url: str | None = None,
    generated_code: str = "",
    case_id: str = "",
    platform_project_id: str = "",
    platform_suite_id: str = "",
    platform_case_id: str = "",
    browser_headless: bool | None = None,
    plan_markdown: str = "",
    action_dsl: str = "",
    source_case_id: str = "",
    llm_provider: str = "",
    llm_model: str = "",
    save_passed_case: bool = False,
    resolve_route_assets: bool = False,
    unknown_failure_policy: str | None = None,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("start_case_run")
    return _dump(
        get_default_service().start_case_run(
            RunnerRequest(
                instruction=instruction,
                initial_url=initial_url,
                generated_code=generated_code,
                case_id=case_id,
                platform_project_id=platform_project_id,
                platform_suite_id=platform_suite_id,
                platform_case_id=platform_case_id,
                browser_headless=browser_headless,
                plan_markdown=plan_markdown,
                action_dsl=action_dsl,
                source_case_id=source_case_id,
                llm_provider=llm_provider,
                llm_model=llm_model,
                save_passed_case=save_passed_case,
                resolve_route_assets=resolve_route_assets,
                unknown_failure_policy=unknown_failure_policy,
            )
        )
    )


@mcp.tool(description="Start Runner for all generated suite items in dependency order where available.")
def start_suite_run(
    suite_id: str,
    initial_url: str | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    browser_headless: bool | None = None,
    stop_on_failure: bool = True,
    pipeline_mode: bool = True,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("start_suite_run")
    return _dump(
        get_default_service().start_suite_run(
            SuiteRunRequest(
                suite_id=suite_id,
                initial_url=initial_url,
                llm_provider=llm_provider,
                llm_model=llm_model,
                browser_headless=browser_headless,
                stop_on_failure=stop_on_failure,
                pipeline_mode=pipeline_mode,
            )
        )
    )


@mcp.tool(
    description=(
        "Start the API Document Parser for OpenAPI/Swagger JSON, YAML, or normalized "
        "platform operation data. Returns job_id."
    )
)
def run_api_document_parser(
    document: dict[str, Any] | str,
    operation_ids: list[str] | None = None,
) -> dict[str, Any]:
    return _dump(
        get_default_service().start_api_document_parser(
            ApiDocumentParserRequest(
                document=document,
                operation_ids=operation_ids or [],
            )
        )
    )


@mcp.tool(
    description=(
        "Start the independent API Planner. It creates positive, negative, boundary "
        "and authentication scenarios from API documentation without browser exploration."
    )
)
def run_api_planner(
    document: dict[str, Any] | str,
    instruction: str = "",
    operation_ids: list[str] | None = None,
    max_scenarios: int = 50,
) -> dict[str, Any]:
    return _dump(
        get_default_service().start_api_planner(
            ApiPlannerRequest(
                document=document,
                instruction=instruction,
                operation_ids=operation_ids or [],
                max_scenarios=max_scenarios,
            )
        )
    )


@mcp.tool(
    description=(
        "Start Karate Generator from a structured API plan. It emits platform-native "
        "Karate DSL as raw .feature content and does not execute a local API runner."
    )
)
def run_karate_generator(
    plan: dict[str, Any],
    suite_name: str = "Karate API tests",
) -> dict[str, Any]:
    return _dump(
        get_default_service().start_karate_generator(
            KarateGeneratorRequest(plan=plan, suite_name=suite_name)
        )
    )


@mcp.tool(
    description=(
        "Start the independent API Failure Analyzer for HTTP status, response body, "
        "schema, authentication, request and service failures."
    )
)
def run_api_failure_analyzer(
    success: bool = False,
    stdout: str = "",
    stderr: str = "",
    error: str = "",
    runner: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return _dump(
        get_default_service().start_api_failure_analyzer(
            ApiFailureAnalyzerRequest(
                success=success,
                stdout=stdout,
                stderr=stderr,
                error=error,
                runner=runner or {},
            )
        )
    )


@mcp.tool(
    description=(
        "Start the Agent-owned API authoring workflow: Document Parser, API Planner, "
        "and Karate Generator. Execution remains owned by the platform Karate Runner."
    )
)
def start_api_auto(
    document: dict[str, Any] | str,
    instruction: str = "",
    operation_ids: list[str] | None = None,
    max_scenarios: int = 50,
    suite_name: str = "Karate API tests",
    case_id: str = "",
) -> dict[str, Any]:
    return _dump(
        get_default_service().start_api_auto(
            ApiAutoRequest(
                document=document,
                instruction=instruction,
                operation_ids=operation_ids or [],
                max_scenarios=max_scenarios,
                suite_name=suite_name,
                case_id=case_id,
            )
        )
    )


@mcp.tool(
    description=(
        "Start a full background Agent workflow: Architect, Planner, Generator, "
        "Runner, optional Healer, and report artifacts. Full Auto recovery is success-first and uses the latest "
        "Runner evidence with configurable candidate, proposal, and elapsed-time budgets."
    )
)
def start_full_agent_run(
    instruction: str,
    initial_url: str | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    case_id: str = "",
    platform_project_id: str = "",
    platform_suite_id: str = "",
    platform_case_id: str = "",
    platform_scenario_id: str = "",
    platform_writeback_case_id: str = "",
    platform_writeback_enabled: bool = False,
    platform_auto_resolve: bool = False,
    platform_target_id: str = "",
    platform_base_url: str = "",
    platform_environment_id: str = "",
    platform_account_id: str = "",
    platform_writeback_required: bool = False,
    platform_execute_after_writeback: bool = True,
    max_drafts: int | None = None,
    browser_headless: bool | None = None,
    planner_explorer_enabled: bool = True,
    generator_live_verify: bool = False,
    auto_heal: bool = True,
    closed_loop_required: bool = False,
    closed_loop_max_rounds: int = 3,
    closed_loop_max_elapsed_seconds: int = 43200,
    closed_loop_max_repeated_failures: int = 2,
    auto_recovery_max_cycles: int = 50,
    recovery_max_proposals_per_failure: int = 20,
    recovery_max_stagnant_failures: int = 50,
    unknown_failure_policy: str | None = "single_diagnostic_heal",
    allow_full_spec_regeneration: bool | None = None,
    route_asset_match_limit: int = 0,
    direct_reuse_min_score: float = 0.0,
    max_auto_items: int = 30,
    stop_on_failure: bool = True,
    suite_pipeline_mode: bool = True,
    require_architect_approval: bool = False,
    validate_route_assets_before_reuse: bool = False,
    allow_planner_recovery_fallback: bool = True,
    max_permission_mode: bool | None = None,
    allow_security_challenges: bool | None = None,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("start_full_agent_run")
    if platform_target_id or platform_base_url or platform_writeback_required:
        platform_target_id = _authorized_platform_target_id(platform_target_id)
    return _dump(
        get_default_service().start_full_agent_run(
            FullAgentRunRequest(
                instruction=instruction,
                initial_url=initial_url,
                llm_provider=llm_provider,
                llm_model=llm_model,
                case_id=case_id,
                platform_project_id=platform_project_id,
                platform_suite_id=platform_suite_id,
                platform_case_id=platform_case_id,
                platform_scenario_id=platform_scenario_id,
                platform_writeback_case_id=platform_writeback_case_id,
                platform_writeback_enabled=platform_writeback_enabled,
                platform_auto_resolve=platform_auto_resolve,
                platform_target_id=platform_target_id,
                platform_base_url=platform_base_url,
                platform_environment_id=platform_environment_id,
                platform_account_id=platform_account_id,
                platform_writeback_required=platform_writeback_required,
                platform_execute_after_writeback=platform_execute_after_writeback,
                max_drafts=max_drafts,
                browser_headless=browser_headless,
                planner_explorer_enabled=planner_explorer_enabled,
                generator_live_verify=generator_live_verify,
                auto_heal=auto_heal,
                closed_loop_required=closed_loop_required,
                closed_loop_max_rounds=closed_loop_max_rounds,
                closed_loop_max_elapsed_seconds=closed_loop_max_elapsed_seconds,
                closed_loop_max_repeated_failures=closed_loop_max_repeated_failures,
                auto_recovery_max_cycles=auto_recovery_max_cycles,
                recovery_max_proposals_per_failure=recovery_max_proposals_per_failure,
                recovery_max_stagnant_failures=recovery_max_stagnant_failures,
                unknown_failure_policy=unknown_failure_policy,
                allow_full_spec_regeneration=allow_full_spec_regeneration,
                route_asset_match_limit=route_asset_match_limit,
                direct_reuse_min_score=direct_reuse_min_score,
                max_auto_items=max_auto_items,
                stop_on_failure=stop_on_failure,
                suite_pipeline_mode=suite_pipeline_mode,
                require_architect_approval=require_architect_approval,
                validate_route_assets_before_reuse=validate_route_assets_before_reuse,
                allow_planner_recovery_fallback=allow_planner_recovery_fallback,
                max_permission_mode=max_permission_mode,
                allow_security_challenges=allow_security_challenges,
            ),
            owner_client_id=_authenticated_client_id(),
        )
    )


@mcp.tool(
    description=(
        "Run one or more platform-owned UI cases through unattended Auto. "
        "The Agent reads the selected platform environment/account only for the duration of each run, "
        "saves only Runner-verified self-contained Playwright source as a platform version, then invokes "
        "the platform's native readiness/run contracts so its report area remains authoritative. "
        "Platform batch keeps Generator generation-only and gives each accepted candidate one Local Runner; "
        "the retained generator_live_verify field is wire-compatible and does not add an internal Runner. "
        "Rejected duplicate/no-progress proposals are reproposed within a bounded budget and do not consume Runner candidates. "
        "Each cases item accepts platform_case_id, an optional instruction, and an optional platform-pinned "
        "generation_context containing only direct-parent case versions from the project graph. "
        "The Agent never attempts to read graph/history data outside this MCP payload. Returns a parent job_id."
    )
)
def start_platform_batch_auto(
    cases: list[dict[str, Any]],
    platform_project_id: str = "",
    platform_target_id: str = "",
    platform_base_url: str = "",
    platform_environment_id: str = "",
    platform_account_id: str = "",
    llm_provider: str | None = None,
    llm_model: str | None = None,
    browser_headless: bool | None = None,
    generator_live_verify: bool = False,
    stop_on_failure: bool = True,
    auto_heal: bool = True,
    auto_recovery_max_cycles: int = 50,
    recovery_max_proposals_per_failure: int = 20,
    recovery_max_stagnant_failures: int = 50,
    recovery_max_elapsed_seconds: int = 43200,
    unknown_failure_policy: str | None = "single_diagnostic_heal",
    allow_full_spec_regeneration: bool | None = None,
    max_auto_items: int = 30,
    suite_pipeline_mode: bool = True,
    allow_planner_recovery_fallback: bool = True,
    max_permission_mode: bool | None = None,
    allow_security_challenges: bool | None = None,
) -> dict[str, Any]:
    platform_target_id = _authorized_platform_target_id(platform_target_id)
    # The currently deployed platform client predates success-first recovery
    # and still sends its former fixed value `3`.  Treat that exact legacy
    # sentinel as "use the Agent delivery default" so an old caller cannot
    # silently re-enable Candidate #3 exhaustion.  Other explicit values remain
    # caller-controlled and schema-bounded.
    effective_recovery_cycles = (
        50 if auto_recovery_max_cycles == 3 else auto_recovery_max_cycles
    )
    return _dump(
        get_default_service().start_platform_batch_run(
            PlatformBatchRunRequest(
                cases=[PlatformBatchCase.model_validate(item) for item in cases],
                platform_project_id=platform_project_id,
                platform_target_id=platform_target_id,
                platform_base_url=platform_base_url,
                platform_environment_id=platform_environment_id,
                platform_account_id=platform_account_id,
                llm_provider=llm_provider,
                llm_model=llm_model,
                browser_headless=browser_headless,
                generator_live_verify=generator_live_verify,
                stop_on_failure=stop_on_failure,
                auto_heal=auto_heal,
                auto_recovery_max_cycles=effective_recovery_cycles,
                recovery_max_proposals_per_failure=recovery_max_proposals_per_failure,
                recovery_max_stagnant_failures=recovery_max_stagnant_failures,
                recovery_max_elapsed_seconds=recovery_max_elapsed_seconds,
                unknown_failure_policy=unknown_failure_policy,
                allow_full_spec_regeneration=allow_full_spec_regeneration,
                max_auto_items=max_auto_items,
                suite_pipeline_mode=suite_pipeline_mode,
                allow_planner_recovery_fallback=allow_planner_recovery_fallback,
                max_permission_mode=max_permission_mode,
                allow_security_challenges=allow_security_challenges,
            ),
            owner_client_id=_authenticated_client_id(),
        )
    )


@mcp.tool(
    description=(
        "Run one existing case through a success-first evidence-led recovery loop with configurable time, proposal, "
        "and distinct Runner-candidate budgets. Rejected duplicate/no-progress proposals do not consume Runner candidates. "
        "Architect is not part of Auto; use the separate case-split tool before Auto when decomposition is needed."
    )
)
def start_auto_agent_run(
    instruction: str,
    initial_url: str | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    case_id: str = "",
    platform_project_id: str = "",
    platform_suite_id: str = "",
    platform_case_id: str = "",
    max_drafts: int | None = None,
    browser_headless: bool | None = None,
    planner_explorer_enabled: bool = True,
    generator_live_verify: bool = False,
    auto_heal: bool = True,
    auto_recovery_max_cycles: int = 50,
    recovery_max_proposals_per_failure: int = 20,
    recovery_max_stagnant_failures: int = 50,
    closed_loop_max_elapsed_seconds: int = 43200,
    unknown_failure_policy: str | None = "single_diagnostic_heal",
    allow_full_spec_regeneration: bool | None = None,
    route_asset_match_limit: int = 0,
    direct_reuse_min_score: float = 0.0,
    max_auto_items: int = 30,
    stop_on_failure: bool = True,
    suite_pipeline_mode: bool = True,
    require_architect_approval: bool = False,
    validate_route_assets_before_reuse: bool = False,
    allow_planner_recovery_fallback: bool = True,
    max_permission_mode: bool | None = None,
    allow_security_challenges: bool | None = None,
) -> dict[str, Any]:
    if not (case_id.strip() or platform_case_id.strip()):
        raise ValueError("Auto 只运行已经存在的单个用例，请提供 case_id 或 platform_case_id；需要拆分时请先使用独立的用例拆分功能。")
    return start_full_agent_run(
        instruction=instruction,
        initial_url=initial_url,
        llm_provider=llm_provider,
        llm_model=llm_model,
        case_id=case_id,
        platform_project_id=platform_project_id,
        platform_suite_id=platform_suite_id,
        platform_case_id=platform_case_id,
        max_drafts=max_drafts,
        browser_headless=browser_headless,
        planner_explorer_enabled=planner_explorer_enabled,
        generator_live_verify=False,
        auto_heal=auto_heal,
        closed_loop_required=False,
        closed_loop_max_elapsed_seconds=closed_loop_max_elapsed_seconds,
        auto_recovery_max_cycles=auto_recovery_max_cycles,
        recovery_max_proposals_per_failure=recovery_max_proposals_per_failure,
        recovery_max_stagnant_failures=recovery_max_stagnant_failures,
        unknown_failure_policy=unknown_failure_policy,
        allow_full_spec_regeneration=allow_full_spec_regeneration,
        route_asset_match_limit=route_asset_match_limit,
        direct_reuse_min_score=direct_reuse_min_score,
        max_auto_items=max_auto_items,
        stop_on_failure=stop_on_failure,
        suite_pipeline_mode=suite_pipeline_mode,
        require_architect_approval=require_architect_approval,
        validate_route_assets_before_reuse=validate_route_assets_before_reuse,
        allow_planner_recovery_fallback=allow_planner_recovery_fallback,
        max_permission_mode=max_permission_mode,
        allow_security_challenges=allow_security_challenges,
    )


@mcp.tool(
    description=(
        "Return an Architect-created suite draft for external platform review. "
        "Use this when start_full_agent_run returns a waiting_approval job."
    )
)
def get_suite_state(suite_id: str) -> dict[str, Any]:
    _require_local_or_extended_remote_access("get_suite_state")
    return get_default_service().get_suite_state(suite_id)


@mcp.tool(
    description=(
        "Apply platform-edited Architect split results. The caller may edit/add route "
        "fragments and case drafts or delete items before approval. Each route/draft item "
        "is a SuiteItemPatchRequest-shaped object; blank item_id creates a new item."
    )
)
def update_suite_items(
    suite_id: str,
    routes: list[dict[str, Any]] | None = None,
    drafts: list[dict[str, Any]] | None = None,
    delete_route_ids: list[str] | None = None,
    delete_draft_ids: list[str] | None = None,
    approve_after_edit: bool = False,
    max_permission_mode: bool | None = None,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("update_suite_items")
    return get_default_service().update_suite_items(
        SuiteUpdateRequest(
            suite_id=suite_id,
            routes=[SuiteItemPatchRequest.model_validate(item) for item in (routes or [])],
            drafts=[SuiteItemPatchRequest.model_validate(item) for item in (drafts or [])],
            delete_route_ids=delete_route_ids or [],
            delete_draft_ids=delete_draft_ids or [],
            approve_after_edit=approve_after_edit,
            max_permission_mode=max_permission_mode,
        )
    )


@mcp.tool(description="Approve an Architect suite after human review so it can be executed by suite/full-agent tools.")
def approve_suite(
    suite_id: str,
    approve_routes: bool = True,
    approve_drafts: bool = True,
    max_permission_mode: bool | None = None,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("approve_suite")
    return get_default_service().approve_suite(
        SuiteApprovalRequest(
            suite_id=suite_id,
            approve_routes=approve_routes,
            approve_drafts=approve_drafts,
            max_permission_mode=max_permission_mode,
        )
    )


@mcp.tool(
    description=(
        "Continue a full-agent job that is waiting_approval after Architect. "
        "Call update_suite_items first if the platform user edited the split result, "
        "then call this tool to approve and resume the same job_id."
    )
)
def continue_full_agent_run(
    job_id: str,
    suite_id: str = "",
    approve_suite: bool = True,
    max_permission_mode: bool | None = None,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("continue_full_agent_run")
    return _dump(
        get_default_service().continue_full_agent_run(
            FullAgentContinueRequest(
                job_id=job_id,
                suite_id=suite_id,
                approve_suite=approve_suite,
                max_permission_mode=max_permission_mode,
            )
        )
    )


@mcp.tool(
    description=(
        "Start the Healer Agent from Runner evidence or human review feedback. "
        "It repairs generated Playwright code and stores healed_code in case state."
    )
)
def run_healer(
    instruction: str,
    initial_url: str | None = None,
    llm_provider: str | None = None,
    llm_model: str | None = None,
    case_id: str = "",
    platform_project_id: str = "",
    platform_suite_id: str = "",
    platform_case_id: str = "",
    approved_plan: str = "",
    action_dsl: str = "",
    generated_code: str = "",
    failure_context: str = "",
    allow_full_spec_regeneration: bool | None = None,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("run_healer")
    return _dump(
        get_default_service().start_healer(
            HealerRequest(
                instruction=instruction,
                initial_url=initial_url,
                llm_provider=llm_provider,
                llm_model=llm_model,
                case_id=case_id,
                platform_project_id=platform_project_id,
                platform_suite_id=platform_suite_id,
                platform_case_id=platform_case_id,
                approved_plan=approved_plan,
                action_dsl=action_dsl,
                generated_code=generated_code,
                failure_context=failure_context,
                allow_full_spec_regeneration=allow_full_spec_regeneration,
            )
        )
    )


@mcp.tool(description="Return all persisted intermediate state for one Agent case.")
def get_case_state(case_id: str) -> dict[str, Any]:
    _require_local_or_extended_remote_access("get_case_state")
    return _dump(get_default_service().get_case_state(case_id))


@mcp.tool(
    description=(
        "Return job status, current stage, progress, events, errors, and artifact references. "
        "artifact_refs includes verified_playwright_code_paths/final_generated_code_path for code "
        "that the final Runner proved, pipeline_contract_gaps/recovery attempts when semantic suite coverage "
        "was incomplete, plus context_budget telemetry and platform generation-context references when available."
    )
)
def get_job_status(job_id: str, include_large_artifacts: bool = False) -> dict[str, Any]:
    return _dump(
        get_default_service().get_job_status(
            job_id,
            include_large_artifacts=include_large_artifacts,
            requesting_client_id=_authenticated_client_id(),
        )
    )


@mcp.tool(
    description=(
        "Stop a queued, running, or waiting-approval Agent job. The job is exposed as failed "
        "with result.cancelled=true for compatibility with existing platform status values. "
        "Active Playwright/Chromium subprocesses are terminated as a process tree."
    )
)
def cancel_job(job_id: str, reason: str = "") -> dict[str, Any]:
    return _dump(
        get_default_service().cancel_job(
            job_id,
            requesting_client_id=_authenticated_client_id(),
            reason=reason.strip() or "\u4efb\u52a1\u5df2\u7531\u7528\u6237\u505c\u6b62\u3002",
        )
    )


@mcp.tool(description="Return structured context-budget and prompt/tool-history compaction telemetry for a job.")
def get_context_budget_status(job_id: str) -> dict[str, Any]:
    return get_default_service().get_context_budget_status(
        job_id,
        requesting_client_id=_authenticated_client_id(),
    )


@mcp.tool(description="Return report Markdown and evidence references for a job, run, or case.")
def get_run_report(job_id: str = "", run_id: str = "", case_id: str = "") -> dict[str, Any]:
    return _dump(
        get_default_service().get_run_report(
            job_id=job_id,
            run_id=run_id,
            case_id=case_id,
            requesting_client_id=_authenticated_client_id(),
        )
    )


@mcp.tool(description="Deprecated no-op: Agent-side route asset matching was removed; use platform generation_context.")
def match_route_assets(initial_url: str | None, instruction: str, limit: int = 5) -> dict[str, Any]:
    _require_local_or_extended_remote_access("match_route_assets")
    return get_default_service().match_route_assets(initial_url=initial_url, instruction=instruction, limit=limit)


@mcp.tool(description="Deprecated no-op: Agent-side route asset storage was removed.")
def get_route_asset_library(initial_url: str | None = None, include_archived: bool = True) -> dict[str, Any]:
    _require_local_or_extended_remote_access("get_route_asset_library")
    return get_default_service().get_route_asset_library(
        initial_url=initial_url,
        include_archived=include_archived,
    )


@mcp.tool(
    description=(
        "Deprecated no-op. Pass direct parent case versions through generation_context "
        "instead of resolving Agent-owned route assets."
    )
)
def resolve_route_asset_artifacts(
    instruction: str = "",
    initial_url: str | None = None,
    case_id: str = "",
    suite_id: str = "",
    suite_item_id: str = "",
    platform_project_id: str = "",
    platform_suite_id: str = "",
    platform_case_id: str = "",
    route_asset_ids: list[str] | None = None,
    include_generated_code: bool = True,
    persist_to_case_state: bool = True,
    mark_used: bool = True,
    match_limit: int = 1,
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("resolve_route_asset_artifacts")
    return _dump(
        get_default_service().resolve_route_asset_artifacts(
            RouteAssetArtifactsRequest(
                instruction=instruction,
                initial_url=initial_url,
                case_id=case_id,
                suite_id=suite_id,
                suite_item_id=suite_item_id,
                platform_project_id=platform_project_id,
                platform_suite_id=platform_suite_id,
                platform_case_id=platform_case_id,
                route_asset_ids=route_asset_ids or [],
                include_generated_code=include_generated_code,
                persist_to_case_state=persist_to_case_state,
                mark_used=mark_used,
                match_limit=match_limit,
            )
        )
    )


@mcp.tool(
    description=(
        "Deprecated no-op. Prerequisite nodes are persisted by the test platform, "
        "not promoted into an Agent-owned asset library."
    )
)
def save_route_asset(
    suite_id: str = "",
    route_id: str = "",
    title: str = "",
    instruction: str = "",
    initial_url: str | None = None,
    depends_on_assets: list[str] | None = None,
    start: str = "",
    end: str = "",
    checkpoint_url_hint: str = "",
    checkpoint_visible_texts: list[str] | None = None,
    checkpoint_notes: str = "",
    plan_markdown: str = "",
    action_dsl: str = "",
    generated_code: str = "",
    generated_code_origin: str = "",
    runner_run_dir: str = "",
    tags: list[str] | None = None,
    notes: str = "",
) -> dict[str, Any]:
    _require_local_or_extended_remote_access("save_route_asset")
    return get_default_service().save_route_asset(
        RouteAssetSaveRequest(
            suite_id=suite_id,
            route_id=route_id,
            title=title,
            instruction=instruction,
            initial_url=initial_url,
            depends_on_assets=depends_on_assets or [],
            start=start,
            end=end,
            checkpoint_url_hint=checkpoint_url_hint,
            checkpoint_visible_texts=checkpoint_visible_texts or [],
            checkpoint_notes=checkpoint_notes,
            plan_markdown=plan_markdown,
            action_dsl=action_dsl,
            generated_code=generated_code,
            generated_code_origin=generated_code_origin,
            runner_run_dir=runner_run_dir,
            tags=tags or [],
            notes=notes,
        )
    )


def main() -> None:
    mcp.run(transport=_mcp_transport())


if __name__ == "__main__":
    main()
