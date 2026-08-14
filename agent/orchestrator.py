"""Orchestrator for the staged planner/executor/healer/reporter workflow."""

from __future__ import annotations

import asyncio
import os
import threading
from typing import Awaitable, Callable, TypeVar

from .architect import draft_test_cases
from .executor import execute_test_plan
from .generator import generate_playwright_test
from .healer import analyze_failure, build_failure_context
from .healer import finalize_healer_result, heal_generated_test
from .mcp_client import playwright_mcp_session
from .planner import plan_from_site, plan_test_task
from .reporter import create_bug_draft
from .runner import run_playwright_runner
from .schemas import (
    CaseAdaptResult,
    ExecutionResult,
    GeneratedTestResult,
    HealerRunResult,
    OrchestratorRunResult,
    PlannerRunResult,
    RunnerResult,
    TestArchitectResult,
    TestPlan,
    TestPlanStep,
    TestTask,
)
from .safety import redact_sensitive_text, validate_initial_url, validate_user_request
from .strategy_agents import Generator, Planner, UIGenerationStrategy, UIPlanningStrategy


MAX_TRANSIENT_AGENT_ATTEMPTS = 3


def _case_split_browser_error_zh(exc: BaseException) -> str:
    leaves: list[str] = []
    stack: list[BaseException] = [exc]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        nested = getattr(current, "exceptions", None)
        if isinstance(nested, (list, tuple)):
            stack.extend(item for item in nested if isinstance(item, BaseException))
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)
        text = redact_sensitive_text(str(current).strip())
        if text and "taskgroup" not in text.lower():
            leaves.append(text)

    details = list(dict.fromkeys(leaves))
    detail = details[-1] if details else redact_sensitive_text(str(exc) or type(exc).__name__)
    prioritized = next(
        (
            item
            for item in details
            if "failed to load init page" in item.lower()
        ),
        None,
    )
    if prioritized is None:
        prioritized = next(
            (
                item
                for item in details
                if "no running event loop" not in item.lower()
                and "unhandled errors" not in item.lower()
            ),
            None,
        )
    detail = prioritized or detail
    lower = detail.lower()
    if "failed to load init page" in lower:
        return "浏览器登录初始化脚本加载失败，请重启 Agent MCP 服务后重试。"
    if "parsing css selector" in lower or "does not match any elements" in lower:
        return "登录后的目标页面元素尚未出现或无法定位，请在可见浏览器中确认当前页面是否已完成跳转。"
    if "login" in lower and any(marker in lower for marker in ("incorrect", "invalid", "不正确", "错误")):
        return "登录页提示账号、密码或验证码不正确。"
    if "npx" in lower or "mcp" in lower or "connect" in lower:
        return "无法启动页面探索浏览器，请检查 Node.js、Playwright MCP 和网络连接。"
    if "timeout" in lower or "timed out" in lower or "超时" in detail:
        return "登录或页面探索等待超时，请在可见浏览器中检查页面状态。"
    if "no running event loop" in lower:
        return "页面探索服务的运行状态异常，请重启 Agent MCP 服务后重新拆分。"
    return f"登录或页面探索没有完成：{detail[:240]}"
TRANSIENT_AGENT_ERROR_MARKERS = (
    "status 408",
    "status 429",
    "status 500",
    "status 502",
    "status 503",
    "status 504",
    "unexpected eof",
    "connection reset",
    "connection aborted",
    "connection refused",
    "connection error",
    "could not connect",
    "api connection",
    "temporarily unavailable",
    "timed out",
    "timeout",
)
MODEL_FAILOVER_ERROR_MARKERS = (
    "status 401",
    "status 403",
    "status 404",
    "invalid api key",
    "incorrect api key",
    "api key not valid",
    "authentication_error",
    "unauthorized",
    "permission denied",
    "insufficient_quota",
    "quota",
    "rate limit",
    "resource exhausted",
    "resource_exhausted",
    "model not found",
    "model is not available",
    "deployment not found",
    "invalid or revoked",
    "lacks permission",
    "not authorized",
    "cannot use it",
    "missing openai_api_key",
    "missing dashscope_api_key",
)

_ModelResultT = TypeVar("_ModelResultT")


def _is_transient_agent_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in TRANSIENT_AGENT_ERROR_MARKERS)


def _is_model_failover_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return _is_transient_agent_error(exc) or any(marker in text for marker in MODEL_FAILOVER_ERROR_MARKERS)


def is_model_provider_failure_text(value: object) -> bool:
    """Classify returned stage errors that represent model infrastructure.

    Planner/Generator strategy objects intentionally return structured failure
    results for ordinary plan/DSL problems. Some model clients also get caught
    there, so the failover wrapper must recognize specific provider failures in
    a returned result without treating browser/MCP timeouts as model failures.
    """

    text = str(value or "").casefold()
    if any(marker in text for marker in MODEL_FAILOVER_ERROR_MARKERS):
        return True
    return any(
        marker in text
        for marker in (
            "could not connect to openai",
            "could not connect to gemini",
            "could not connect to alibaba qwen",
            "could not connect to dashscope",
            "api connection error",
            "model request failed",
            "unsupported llm_provider",
            "missing api key",
        )
    )


def _returned_model_failure(result: object) -> RuntimeError | None:
    if getattr(result, "success", None) is not False:
        return None
    error = str(getattr(result, "error", "") or "").strip()
    if not error or not is_model_provider_failure_text(error):
        return None
    return RuntimeError(error)


async def _wait_before_agent_retry(attempt: int) -> None:
    await asyncio.sleep(min(4.0, 0.75 * attempt))


def _load_runtime_config(
    *,
    instruction: str,
    initial_url: str | None,
    llm_provider: str | None,
    llm_model: str | None,
    validate_model_config: bool = True,
) -> tuple[TestTask, str, str]:
    from .graph import _model_name, _provider_spec, _validate_model_config

    provider_id = _provider_spec(llm_provider).id
    model_name = _model_name(_provider_spec(provider_id), llm_model)
    normalized_url = validate_initial_url(initial_url)
    validate_user_request(instruction, normalized_url)
    if validate_model_config:
        _validate_model_config(provider_id, model_name)
    task = TestTask(
        instruction=instruction,
        initial_url=normalized_url,
        llm_provider=provider_id,
        llm_model=model_name,
    )
    return task, provider_id, model_name


def _load_healer_model_config(default_provider_id: str, default_model_name: str) -> tuple[str, str, bool]:
    from .graph import _model_name, _provider_spec

    provider_override = os.getenv("HEALER_LLM_PROVIDER", "").strip()
    model_override = os.getenv("HEALER_LLM_MODEL", "").strip()
    if not provider_override and not model_override:
        return default_provider_id, default_model_name, False

    provider_id = _provider_spec(provider_override or default_provider_id).id
    model_candidate = model_override
    if not model_candidate and provider_id == default_provider_id:
        model_candidate = default_model_name

    model_name = _model_name(_provider_spec(provider_id), model_candidate)
    return provider_id, model_name, True


def _load_architect_model_config(default_provider_id: str, default_model_name: str) -> tuple[str, str, bool]:
    from .graph import _model_name, _provider_spec

    provider_override = os.getenv("ARCHITECT_LLM_PROVIDER", "").strip()
    model_override = os.getenv("ARCHITECT_LLM_MODEL", "").strip()
    if not provider_override and not model_override:
        return default_provider_id, default_model_name, False

    provider_id = _provider_spec(provider_override or default_provider_id).id
    model_candidate = model_override
    if not model_candidate and provider_id == default_provider_id:
        model_candidate = default_model_name

    model_name = _model_name(_provider_spec(provider_id), model_candidate)
    return provider_id, model_name, True


def _load_model_failover_configs(
    primary_provider_id: str,
    primary_model_name: str,
    *,
    stage: str,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Resolve an ordered, secret-free provider/model failover chain.

    Entries use ``provider`` or ``provider=model``. Stage-specific settings
    override ``AGENT_LLM_FAILOVER_PROVIDERS`` when non-empty.
    """
    from .graph import _model_name, _provider_spec, _validate_model_config, llm_provider_ids

    raw = os.getenv(f"{stage.upper()}_LLM_FAILOVER_PROVIDERS", "").strip()
    if not raw:
        raw = os.getenv("AGENT_LLM_FAILOVER_PROVIDERS", "").strip()
    configs = [(primary_provider_id, primary_model_name)]
    notes: list[str] = []
    entries = [part.strip() for part in raw.split(",") if part.strip()]
    auto_failover_enabled = os.getenv("AGENT_LLM_AUTO_FAILOVER", "true").strip().casefold() not in {
        "0",
        "false",
        "no",
        "off",
    }
    if not entries and auto_failover_enabled:
        preferred_provider_ids = [
            os.getenv(f"{stage.upper()}_LLM_PROVIDER", "").strip(),
            os.getenv("ARCHITECT_LLM_PROVIDER", "").strip(),
            os.getenv("HEALER_LLM_PROVIDER", "").strip(),
            os.getenv("LLM_PROVIDER", "").strip(),
            "openai_http",
            "openai",
            *llm_provider_ids(),
        ]
        seen_provider_ids: set[str] = set()
        for provider_value in preferred_provider_ids:
            if not provider_value:
                continue
            try:
                provider_id = _provider_spec(provider_value).id
            except Exception:
                continue
            if provider_id == primary_provider_id or provider_id in seen_provider_ids:
                continue
            seen_provider_ids.add(provider_id)
            try:
                model_name = _model_name(_provider_spec(provider_id), None)
                _validate_model_config(provider_id, model_name)
            except Exception:
                # Automatic discovery only includes locally complete provider
                # configurations. Explicit chains below retain their detailed
                # validation notes and failures.
                continue
            configs.append((provider_id, model_name))
        if len(configs) > 1:
            notes.append(
                f"{stage.title()} automatically discovered {len(configs) - 1} configured failover provider(s)."
            )

    for entry in entries:
        if not entry:
            continue
        provider_value, separator, model_value = entry.partition("=")
        try:
            provider_id = _provider_spec(provider_value.strip()).id
            model_name = _model_name(
                _provider_spec(provider_id),
                model_value.strip() if separator else None,
            )
        except Exception as exc:
            notes.append(
                f"{stage.title()} skipped invalid failover entry {entry!r}: {type(exc).__name__}: {exc}"
            )
            continue
        if (provider_id, model_name) not in configs:
            configs.append((provider_id, model_name))
    return configs, notes


async def _run_model_stage_with_failover(
    *,
    stage: str,
    primary_provider_id: str,
    primary_model_name: str,
    invoke: Callable[[str, str], Awaitable[_ModelResultT]],
    transient_scope: str = "model",
) -> tuple[_ModelResultT, list[str]]:
    from .graph import _validate_model_config

    configs, steps = _load_model_failover_configs(
        primary_provider_id,
        primary_model_name,
        stage=stage,
    )
    last_error: BaseException | None = None
    stage_label = stage.title()
    for config_index, (provider_id, model_name) in enumerate(configs):
        has_next = config_index + 1 < len(configs)
        try:
            _validate_model_config(provider_id, model_name)
        except Exception as exc:
            last_error = exc
            if has_next:
                steps.append(
                    f"{stage_label} provider {provider_id}/{model_name} is unavailable; switching automatically."
                )
                continue
            raise

        for attempt in range(1, MAX_TRANSIENT_AGENT_ATTEMPTS + 1):
            try:
                result = await invoke(provider_id, model_name)
                returned_failure = _returned_model_failure(result)
                if returned_failure is not None:
                    raise returned_failure
                if config_index:
                    steps.append(
                        f"{stage_label} failover succeeded with {provider_id}/{model_name}."
                    )
                return result, steps
            except Exception as exc:
                last_error = exc
                if attempt < MAX_TRANSIENT_AGENT_ATTEMPTS and _is_transient_agent_error(exc):
                    steps.append(
                        f"{stage_label} transient {transient_scope} failure on attempt {attempt}; retrying automatically."
                    )
                    await _wait_before_agent_retry(attempt)
                    continue
                break

        if has_next and last_error is not None and _is_model_failover_error(last_error):
            next_provider_id, next_model_name = configs[config_index + 1]
            steps.append(
                f"{stage_label} provider {provider_id}/{model_name} remained unavailable; "
                f"switching to {next_provider_id}/{next_model_name}."
            )
            continue
        if last_error is not None:
            raise last_error

    if last_error is not None:
        raise last_error
    raise RuntimeError(f"{stage_label} failover chain contained no runnable model.")


async def run_planner_agent(
    *,
    instruction: str,
    initial_url: str | None,
    llm_provider: str | None,
    llm_model: str | None,
    existing_plan: str | None = None,
    revision_feedback: str | None = None,
    browser_headless: bool | None = None,
    explorer_enabled: bool = True,
    prepared_case_context: str = "",
    setup_action_dsl: str = "",
    generation_context: str = "",
    max_permission_mode: bool | None = None,
    allow_security_challenges: bool | None = None,
) -> PlannerRunResult:
    try:
        task, provider_id, model_name = _load_runtime_config(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=llm_provider,
            llm_model=llm_model,
            validate_model_config=False,
        )
        async with playwright_mcp_session(headless=browser_headless) as mcp:
            async def invoke(candidate_provider_id: str, candidate_model_name: str) -> PlannerRunResult:
                candidate_task = task.model_copy(
                    update={
                        "llm_provider": candidate_provider_id,
                        "llm_model": candidate_model_name,
                    }
                )
                return await Planner(UIPlanningStrategy(plan_from_site)).run(
                    task=candidate_task,
                    mcp=mcp,
                    provider_id=candidate_provider_id,
                    model_name=candidate_model_name,
                    existing_plan=existing_plan,
                    revision_feedback=revision_feedback,
                    explorer_enabled=explorer_enabled,
                    prepared_case_context=prepared_case_context,
                    setup_action_dsl=setup_action_dsl,
                    generation_context=generation_context,
                    max_permission_mode=max_permission_mode,
                    allow_security_challenges=allow_security_challenges,
                )

            result, retry_steps = await _run_model_stage_with_failover(
                stage="planner",
                primary_provider_id=provider_id,
                primary_model_name=model_name,
                invoke=invoke,
                transient_scope="model/MCP",
            )
            if explorer_enabled and prepared_case_context.strip() and setup_action_dsl.strip():
                result.steps.insert(0, "Planner replayed verified setup assets first, then used Explorer mode for the remaining target-specific flow.")
            elif explorer_enabled:
                result.steps.insert(0, "Explorer Planner observed the target site and generated a Markdown test plan.")
            else:
                result.steps.insert(0, "Planner observed the target site and generated a Markdown test plan.")
            if retry_steps:
                result.steps[1:1] = retry_steps
            return result
    except Exception as exc:
        from .graph import _diagnostic_error_message

        message = _diagnostic_error_message(exc, llm_provider, stage="planner")
        return PlannerRunResult(
            success=False,
            error=message,
            steps=[f"Planner failed: {type(exc).__name__}: {message or exc}"],
        )


async def run_architect_agent(
    *,
    instruction: str,
    initial_url: str | None,
    llm_provider: str | None,
    llm_model: str | None,
    max_drafts: int | None = None,
    max_permission_mode: bool | None = None,
    isolated_context: bool = False,
    browser_discovery_required: bool = False,
    runtime_credentials: dict[str, str] | None = None,
) -> TestArchitectResult:
    try:
        task, provider_id, model_name = _load_runtime_config(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=llm_provider,
            llm_model=llm_model,
            validate_model_config=False,
        )
        architect_provider_id, architect_model_name, used_override = _load_architect_model_config(provider_id, model_name)
        page_facts = ""
        discovery_steps: list[str] = []
        if browser_discovery_required:
            from .architect_discovery import discover_page_facts
            from .mcp_client import playwright_mcp_session

            credentials = dict(runtime_credentials or {})
            try:
                async with playwright_mcp_session(
                    headless=False,
                    secrets=credentials,
                ) as mcp:
                    discovery = await discover_page_facts(
                        instruction=task.instruction,
                        initial_url=task.initial_url or "",
                        mcp=mcp,
                        provider_id=architect_provider_id,
                        model_name=architect_model_name,
                        auth_strategy=credentials.get("TEST_AUTH_STRATEGY", ""),
                        expect_authenticated=credentials.get("TEST_AUTH_STRATEGY", "").lower()
                        in {"password_login", "username_password"},
                        secret_names=[
                            key
                            for key in credentials
                            if key.startswith("TEST_") and key not in {"TEST_BASE_URL", "TEST_AUTH_STRATEGY"}
                        ],
                    )
            except Exception as exc:
                message = _case_split_browser_error_zh(exc)
                return TestArchitectResult(
                    success=False,
                    summary="没有取得可靠的登录后页面事实，因此没有生成用例。",
                    steps=["正在登录并探索真实页面。", "页面探索未完成，已停止拆分。"],
                    error=message,
                )
            discovery_steps = discovery.steps
            if not discovery.success:
                return TestArchitectResult(
                    success=False,
                    summary="未能取得可靠的登录后页面事实，因此没有生成用例。",
                    steps=["正在登录并探索真实页面。", *discovery_steps[-12:]],
                    error=discovery.blocked_reason or "登录或页面探索受阻。",
                )
            page_facts = discovery.facts_json()

        async def invoke(candidate_provider_id: str, candidate_model_name: str) -> TestArchitectResult:
            candidate_task = task.model_copy(
                update={
                    "llm_provider": candidate_provider_id,
                    "llm_model": candidate_model_name,
                }
            )
            return await draft_test_cases(
                task=candidate_task,
                provider_id=candidate_provider_id,
                model_name=candidate_model_name,
                max_drafts=max_drafts,
                max_permission_mode=max_permission_mode,
                isolated_context=isolated_context,
                page_facts=page_facts,
            )

        result, retry_steps = await _run_model_stage_with_failover(
            stage="architect",
            primary_provider_id=architect_provider_id,
            primary_model_name=architect_model_name,
            invoke=invoke,
        )
        if used_override:
            result.steps.insert(0, f"Test Architect used model override: {architect_provider_id}/{architect_model_name}.")
        if retry_steps:
            result.steps[:0] = retry_steps
        if browser_discovery_required:
            result.steps[:0] = [
                "已使用所选环境和账号登录，并完成只读页面探索。",
                *discovery_steps[-12:],
            ]
        return result
    except Exception as exc:
        from .graph import _diagnostic_error_message

        message = _diagnostic_error_message(exc, llm_provider, stage="architect")
        return TestArchitectResult(
            success=False,
            error=message,
            steps=[f"Test Architect failed: {type(exc).__name__}: {message or exc}"],
        )


async def run_generator_agent(
    *,
    instruction: str,
    initial_url: str | None,
    llm_provider: str | None,
    llm_model: str | None,
    approved_plan: str,
    verify_with_runner: bool = False,
    case_id: str = "",
    browser_headless: bool | None = None,
    setup_action_dsl: str = "",
    setup_context: str = "",
    generation_context: str = "",
    recovery_dossier: object | None = None,
) -> GeneratedTestResult:
    try:
        task, provider_id, model_name = _load_runtime_config(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=llm_provider,
            llm_model=llm_model,
            validate_model_config=False,
        )
        async def invoke(candidate_provider_id: str, candidate_model_name: str) -> GeneratedTestResult:
            candidate_task = task.model_copy(
                update={
                    "llm_provider": candidate_provider_id,
                    "llm_model": candidate_model_name,
                }
            )
            return await Generator(UIGenerationStrategy(generate_playwright_test)).run(
                task=candidate_task,
                approved_plan=approved_plan,
                provider_id=candidate_provider_id,
                model_name=candidate_model_name,
                verify_with_runner=verify_with_runner,
                case_id=case_id,
                browser_headless=browser_headless,
                setup_action_dsl=setup_action_dsl,
                setup_context=setup_context,
                generation_context=generation_context,
                recovery_dossier=recovery_dossier,
            )

        result, retry_steps = await _run_model_stage_with_failover(
            stage="generator",
            primary_provider_id=provider_id,
            primary_model_name=model_name,
            invoke=invoke,
        )
        if retry_steps:
            result.steps[:0] = retry_steps
        return result
    except Exception as exc:
        from .graph import _diagnostic_error_message

        message = _diagnostic_error_message(exc, llm_provider, stage="generator")
        return GeneratedTestResult(
            success=False,
            error=message,
            steps=[f"Generator failed: {type(exc).__name__}: {message or exc}"],
        )


async def run_case_adapter_agent(
    *,
    instruction: str,
    initial_url: str | None,
    llm_provider: str | None,
    llm_model: str | None,
    source_instruction: str,
    source_plan_markdown: str,
    source_generated_code: str,
) -> CaseAdaptResult:
    # Local saved-case adaptation was removed.  Keep the async signature for
    # old clients, but force the canonical platform-context Planner ->
    # Generator path instead of invoking an LLM over stale Agent artifacts.
    return CaseAdaptResult(
        success=False,
        summary="Agent-side Smart Reuse Adapter is disabled; use platform generation_context.",
        error="CASE_REUSE_DISABLED: TEST_DATA_REQUIRED; run Planner to collect fresh evidence.",
        steps=[
            "Case Adapter was not run because Agent-owned case reuse is removed.",
            "Planner must collect fresh page evidence before Generator runs.",
        ],
    )


def run_runner_agent(
    *,
    instruction: str,
    initial_url: str | None,
    generated_code: str,
    case_id: str = "",
    browser_headless: bool | None = None,
    runtime_env: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
) -> RunnerResult:
    try:
        normalized_url = validate_initial_url(initial_url)
        validate_user_request(instruction, normalized_url)
        return run_playwright_runner(
            generated_code=generated_code,
            initial_url=normalized_url,
            case_id=case_id,
            instruction=instruction,
            browser_headless=browser_headless,
            runtime_env=runtime_env,
            cancel_event=cancel_event,
        )
    except Exception as exc:
        return RunnerResult(
            success=False,
            summary="Runner failed before Playwright Test could start.",
            error=f"{type(exc).__name__}: {exc}",
            steps=[f"Runner failed: {type(exc).__name__}: {exc}"],
        )


def _markdown_plan_to_test_plan(task: TestTask, approved_plan: str) -> TestPlan:
    return TestPlan(
        goal=task.instruction.strip(),
        preconditions=[
            "Use only safe Playwright MCP browser tools.",
            "Execute the human-approved Markdown test plan exactly.",
        ],
        steps=[
            TestPlanStep(
                id="1",
                action=f"Execute this approved Markdown test plan:\n\n{approved_plan.strip()}",
                expected_result="All required actions and assertions in the approved plan pass.",
            )
        ],
        expected_result="The final browser state satisfies the approved test plan and the original user goal.",
        risks=[
            "This Executor runs the approved plan through Playwright MCP. It does not run the generated TypeScript file yet."
        ],
    )


async def run_executor_agent(
    *,
    instruction: str,
    initial_url: str | None,
    llm_provider: str | None,
    llm_model: str | None,
    approved_plan: str,
) -> ExecutionResult:
    try:
        task, provider_id, model_name = _load_runtime_config(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=llm_provider,
            llm_model=llm_model,
        )
        if not approved_plan.strip():
            return ExecutionResult(
                success=False,
                summary="Executor skipped because no approved plan was provided.",
                error="Executor requires an approved Markdown test plan.",
                steps=["Executor skipped because the approved plan is empty."],
            )

        plan = _markdown_plan_to_test_plan(task, approved_plan)
        async with playwright_mcp_session() as mcp:
            result = await execute_test_plan(
                task=task,
                plan=plan,
                mcp=mcp,
                provider_id=provider_id,
                model_name=model_name,
            )
            result.steps.insert(0, "Executor connected to Playwright MCP and executed the approved plan.")
            return result
    except Exception as exc:
        from .graph import _diagnostic_error_message

        message = _diagnostic_error_message(exc, llm_provider, stage="executor")
        return ExecutionResult(
            success=False,
            summary="Executor failed before completing the browser run.",
            error=message,
            steps=[f"Executor failed: {type(exc).__name__}: {message or exc}"],
        )


async def run_healer_agent(
    *,
    instruction: str,
    initial_url: str | None,
    llm_provider: str | None,
    llm_model: str | None,
    approved_plan: str,
    action_dsl: str = "",
    generated_code: str,
    failure_context: str,
    healing_input: dict[str, object] | None = None,
    allow_full_spec_regeneration: bool = True,
) -> HealerRunResult:
    try:
        task, provider_id, model_name = _load_runtime_config(
            instruction=instruction,
            initial_url=initial_url,
            llm_provider=llm_provider,
            llm_model=llm_model,
            validate_model_config=False,
        )
        healer_provider_id, healer_model_name, used_override = _load_healer_model_config(provider_id, model_name)
        async def invoke(candidate_provider_id: str, candidate_model_name: str) -> HealerRunResult:
            candidate_task = task.model_copy(
                update={
                    "llm_provider": candidate_provider_id,
                    "llm_model": candidate_model_name,
                }
            )
            result = await heal_generated_test(
                task=candidate_task,
                approved_plan=approved_plan,
                action_dsl=action_dsl,
                generated_code=generated_code,
                failure_context=failure_context,
                provider_id=candidate_provider_id,
                model_name=candidate_model_name,
                healing_input=healing_input,
            )
            return finalize_healer_result(
                result,
                healing_input=healing_input,
                original_action_dsl=action_dsl,
                original_code=generated_code,
                allow_full_spec_regeneration=allow_full_spec_regeneration,
            )

        result, retry_steps = await _run_model_stage_with_failover(
            stage="healer",
            primary_provider_id=healer_provider_id,
            primary_model_name=healer_model_name,
            invoke=invoke,
        )
        if used_override:
            result.steps.insert(0, f"Healer used model override: {healer_provider_id}/{healer_model_name}.")
        if retry_steps:
            result.steps[:0] = retry_steps
        return result
    except Exception as exc:
        from .graph import _diagnostic_error_message

        message = _diagnostic_error_message(exc, llm_provider, stage="healer")
        return HealerRunResult(
            success=False,
            error=message,
            steps=[f"Healer failed: {type(exc).__name__}: {message or exc}"],
        )


async def run_test_agent_orchestrator(
    *,
    instruction: str,
    initial_url: str | None,
    llm_provider: str | None,
    llm_model: str | None,
) -> OrchestratorRunResult:
    """Reject the retired one-shot Executor/Healer loop.

    Full Playwright UI automation is owned by AgentService. Keeping this
    compatibility symbol as an explicit rejection prevents old callers from
    silently running a second Harness with different retry and gate semantics.
    """

    return OrchestratorRunResult(
        success=False,
        summary="Legacy UI orchestration is disabled; use AgentService full-agent jobs.",
        error=(
            "LEGACY_ORCHESTRATOR_DISABLED: call start_full_agent_run, "
            "start_auto_agent_run, or start_platform_batch_auto."
        ),
        steps=[
            "The legacy graph/orchestrator one-shot recovery path did not run.",
            "AgentService is the authoritative Planner -> Generator -> Runner -> Healer Harness.",
        ],
    )


async def _run_test_agent_orchestrator_legacy(
    *,
    instruction: str,
    initial_url: str | None,
    llm_provider: str | None,
    llm_model: str | None,
) -> OrchestratorRunResult:
    # Imported lazily to avoid a hard module cycle with graph.py.
    from .graph import (
        _known_error_message,
        _diagnostic_error_message,
        _model_name,
        _provider_label,
        _provider_spec,
        _simplified_traceback,
        _validate_model_config,
    )

    steps: list[str] = []
    connected = False
    tool_names: list[str] = []
    provider_id = "openai"
    model_name = ""
    plan = None
    failure_context = None
    heal_attempt = None
    bug_draft = None

    try:
        provider_id = _provider_spec(llm_provider).id
        model_name = _model_name(_provider_spec(provider_id), llm_model)
        normalized_url = validate_initial_url(initial_url)
        validate_user_request(instruction, normalized_url)
        _validate_model_config(provider_id, model_name)

        task = TestTask(
            instruction=instruction,
            initial_url=normalized_url,
            llm_provider=provider_id,
            llm_model=model_name,
        )

        plan = plan_test_task(task)
        steps.append("Planner created a structured test plan.")
        for plan_step in plan.steps:
            steps.append(f"Planner step {plan_step.id}: {plan_step.action}")

        async with playwright_mcp_session() as mcp:
            connected = mcp.connected
            tool_names = mcp.tool_names
            steps.append("Connected to Playwright MCP with a stateful session.")
            steps.append(f"Available safe tools: {', '.join(tool_names)}")
            steps.append(f"Using model provider: {_provider_label(provider_id)}")
            steps.append(f"Using model: {model_name}")

            execution = await execute_test_plan(
                task=task,
                plan=plan,
                mcp=mcp,
                provider_id=provider_id,
                model_name=model_name,
            )
            steps.append("Executor completed plan execution.")
            steps.extend(execution.steps)

            if execution.success:
                return OrchestratorRunResult(
                    success=True,
                    summary=execution.summary,
                    steps=steps,
                    connected=connected,
                    tool_names=tool_names,
                    plan=plan,
                )

            failure_context = build_failure_context(execution)
            heal_attempt = analyze_failure(task, plan, failure_context)
            steps.append(f"Healer decision: {heal_attempt.reason}")

            if heal_attempt.can_retry and heal_attempt.revised_instruction:
                retry_task = task.model_copy(update={"instruction": heal_attempt.revised_instruction})
                retry_execution = await execute_test_plan(
                    task=retry_task,
                    plan=plan,
                    mcp=mcp,
                    provider_id=provider_id,
                    model_name=model_name,
                )
                steps.append("Executor completed Healer retry execution.")
                steps.extend(retry_execution.steps)

                if retry_execution.success:
                    return OrchestratorRunResult(
                        success=True,
                        summary=f"{retry_execution.summary}\n\nHealer recovered this run with one retry.",
                        steps=steps,
                        connected=connected,
                        tool_names=tool_names,
                        plan=plan,
                        failure_context=failure_context,
                        heal_attempt=heal_attempt,
                    )

                failure_context = build_failure_context(retry_execution)

            bug_draft = create_bug_draft(task, plan, failure_context)
            steps.append("Reporter created a bug draft for the unresolved failure.")
            return OrchestratorRunResult(
                success=False,
                summary=execution.summary,
                steps=steps,
                error=failure_context.error,
                connected=connected,
                tool_names=tool_names,
                plan=plan,
                failure_context=failure_context,
                heal_attempt=heal_attempt,
                bug_draft=bug_draft,
            )

    except Exception as exc:
        config_error = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else None
        known_error = _known_error_message(exc, provider_id, stage="orchestrator") or config_error
        diagnostic_error = known_error or _diagnostic_error_message(exc, provider_id, stage="orchestrator")
        steps.append(f"Run failed: {type(exc).__name__}: {diagnostic_error}")
        return OrchestratorRunResult(
            success=False,
            summary=known_error or "The staged Agent workflow failed before completion.",
            steps=steps,
            error=diagnostic_error,
            connected=connected,
            tool_names=tool_names,
            plan=plan,
            failure_context=failure_context,
            heal_attempt=heal_attempt,
            bug_draft=bug_draft,
        )
