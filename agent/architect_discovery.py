"""Read-only, login-aware browser discovery used before platform case splitting."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Literal
from urllib.parse import urlparse
from urllib.parse import urlunparse

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from pydantic import BaseModel, Field, ValidationError

from .action_schema import extract_json_candidate
from .action_schema import action_plan_to_json
from .action_models import ActionPlan, ClickText, LoginWithFields
from .browser_preflight import run_browser_preflight
from .graph import _build_graph, _create_model, _message_text
from .planner_setup import _snapshot_looks_like_login_form, execute_planner_setup_action_dsl
from .safety import redact_sensitive_data, redact_sensitive_text


class DiscoveredPage(BaseModel):
    url: str = ""
    title: str = ""
    purpose: str = ""
    visible_texts: list[str] = Field(default_factory=list)
    controls: list[str] = Field(default_factory=list)
    navigation_targets: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)


class PageDiscoveryResult(BaseModel):
    success: bool = False
    summary: str = ""
    login_status: Literal["not_required", "authenticated", "blocked", "unknown"] = "unknown"
    pages: list[DiscoveredPage] = Field(default_factory=list)
    observed_capabilities: list[str] = Field(default_factory=list)
    blocked_reason: str = ""
    steps: list[str] = Field(default_factory=list)
    raw_output: str = ""

    def facts_json(self) -> str:
        payload = self.model_dump(exclude={"steps", "raw_output"})
        return json.dumps(redact_sensitive_data(payload), ensure_ascii=False, indent=2)


DISCOVERY_SYSTEM_PROMPT = """You perform read-only page discovery before a test-case splitting model is allowed to draft cases.

Your output is evidence, not a test plan. Explore the real site with Playwright MCP and report only features that you actually observed.

Safety and grounding rules:
- Navigate to the supplied initial URL and take a snapshot before acting.
- Stay on the same URL origin. Do not open external sites.
- If a login form blocks the site and password-login secret identifiers are available, fill the matching fields by passing the exact identifier such as TEST_USERNAME or TEST_PASSWORD as the tool value. Playwright MCP resolves these identifiers internally. Never ask for, print, infer, or repeat a real secret value.
- TEST_CAPTCHA, TEST_PHONE, TEST_SMS_CODE, TEST_OTP, and TEST_MFA_CODE may be used in the same way only when the matching field is visibly present.
- A manual token may be used only if the page visibly provides a token field. Never inject scripts, cookies, local storage, headers, or browser state.
- After login, explore only safe navigation: menus, tabs, portal cards, breadcrumbs, pagination, and read-only view/detail pages.
- Never create, edit, save, submit business data, approve, publish, upload, download, enable/disable, confirm, delete, purchase, refund, or trigger any state-changing business action. The login submit button is the only permitted form submission.
- Visit at most 6 same-origin pages and stop once the major visible navigation and functions relevant to the broad requirement are known.
- Keep the JSON compact: per page include at most 8 visible_texts, 12 controls, 8 navigation_targets, and 6 evidence excerpts.
- Every reported page, function, menu, search box, list, form, button, or link must have short evidence copied from a browser observation. Do not infer absent capabilities from common website patterns or from the broad requirement.
- If login is blocked by SMS, changing OTP, QR scan, MFA, CAPTCHA without a configured fixed value, or another human-only challenge, stop and report login_status=blocked.
- If the available evidence is insufficient, report it as blocked. Never fill gaps with plausible guesses.

Return one JSON object only:
{
  "success": true,
  "summary": "short Chinese summary",
  "login_status": "not_required|authenticated|blocked|unknown",
  "pages": [
    {
      "url": "observed same-origin URL",
      "title": "observed page title or heading",
      "purpose": "what this observed page is for",
      "visible_texts": ["exact short observed text"],
      "controls": ["exact observed menu/button/form/search labels"],
      "navigation_targets": ["exact observed safe destinations"],
      "evidence": ["short exact snapshot excerpts supporting the above"]
    }
  ],
  "observed_capabilities": ["capability supported by exact page evidence"],
  "blocked_reason": "empty on success; concrete Chinese reason when blocked"
}
"""


def _same_origin(first: str, second: str) -> bool:
    left = urlparse(first)
    right = urlparse(second)
    return bool(left.scheme and left.netloc and (left.scheme.lower(), left.netloc.lower()) == (right.scheme.lower(), right.netloc.lower()))


def _direct_discovery_landing_url(initial_url: str, instruction: str) -> str:
    """Choose the requested portal landing directly, without route-asset reuse."""

    requirement = instruction.lower()
    parsed = urlparse(initial_url)
    if not parsed.scheme or not parsed.netloc:
        return initial_url
    # 目标平台域名通过环境变量配置（默认空），避免硬编码内部域名。
    rural_platform_host = os.getenv("ARCHITECT_DISCOVERY_RURAL_PLATFORM_HOST", "").strip().lower()
    is_digital_rural_platform = (
        bool(rural_platform_host)
        and (parsed.hostname or "").lower().endswith(rural_platform_host)
        and parsed.port == 60002
    )
    if (
        not is_digital_rural_platform
        and "政务门户" not in instruction
        and "government portal" not in requirement
    ):
        return initial_url
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", "", "", "/workbench/index"))


def _discovery_budget() -> int:
    raw = os.getenv("ARCHITECT_DISCOVERY_MAX_TOOL_CALLS", "").strip()
    if raw.isdigit():
        return max(6, min(40, int(raw)))
    return 24


def _normalized_observation(value: str) -> str:
    return " ".join(str(value or "").lower().split())


def _ground_page_in_observations(page: DiscoveredPage, corpus: str) -> DiscoveredPage | None:
    def observed(value: str) -> bool:
        normalized = _normalized_observation(value)
        return bool(normalized and normalized in corpus)

    grounded = page.model_copy(
        update={
            "title": page.title if observed(page.title) else "",
            "visible_texts": [item for item in page.visible_texts if observed(item)][:20],
            "controls": [item for item in page.controls if observed(item)][:30],
            "navigation_targets": [item for item in page.navigation_targets if observed(item)][:20],
            "evidence": [item for item in page.evidence if observed(item)][:12],
        }
    )
    if not any(
        (
            grounded.title,
            grounded.visible_texts,
            grounded.controls,
            grounded.navigation_targets,
            grounded.evidence,
        )
    ):
        return None
    return grounded


def _build_discovery_message(
    *,
    instruction: str,
    initial_url: str,
    auth_strategy: str,
    secret_names: list[str],
    initial_snapshot: str,
) -> str:
    return "\n".join(
        [
            f"Initial URL: {initial_url}",
            f"Broad requirement: {instruction.strip()}",
            f"Authentication strategy: {auth_strategy or 'none'}",
            "Available Playwright secret identifiers: " + (", ".join(secret_names) if secret_names else "none"),
            "",
            "Initial browser snapshot:",
            initial_snapshot or "No initial snapshot was captured.",
            "",
            "Discover the authenticated site's real, visible structure relevant to the broad requirement, then return the required JSON.",
        ]
    )


async def _repair_discovery_json(
    *,
    provider_id: str,
    model_name: str,
    instruction: str,
    initial_url: str,
    raw_output: str,
    preflight_snapshot: str,
    messages: list[Any],
) -> str:
    observations = [preflight_snapshot[:4000]]
    observations.extend(
        _message_text(message)[:1800]
        for message in messages[-18:]
        if isinstance(message, ToolMessage)
    )
    evidence = "\n\n".join(item for item in observations if item.strip())[:24_000]
    model = _create_model(provider_id, model_name)
    response = await asyncio.wait_for(
        model.ainvoke(
            [
                SystemMessage(
                    content=(
                        "Repair a truncated page-discovery result into one compact, valid JSON object. "
                        "Do not browse and do not invent facts. Use only the supplied browser evidence."
                    )
                ),
                HumanMessage(
                    content="\n".join(
                        [
                            f"Initial URL: {initial_url}",
                            f"Broad requirement: {instruction.strip()}",
                            "Return exactly the PageDiscoveryResult JSON schema from the earlier instructions.",
                            "Use at most 6 pages. Per page use at most 8 visible_texts, 12 controls, "
                            "8 navigation_targets, and 6 short evidence excerpts.",
                            "Keep the complete response below 12000 characters and close every JSON array/object.",
                            "",
                            "Truncated first result:",
                            raw_output[:10_000],
                            "",
                            "Browser evidence:",
                            evidence,
                        ]
                    )
                ),
            ]
        ),
        timeout=90,
    )
    return redact_sensitive_text(_message_text(response).strip())


async def discover_page_facts(
    *,
    instruction: str,
    initial_url: str,
    mcp: Any,
    provider_id: str,
    model_name: str,
    auth_strategy: str = "",
    secret_names: list[str] | None = None,
    expect_authenticated: bool = False,
) -> PageDiscoveryResult:
    discovery_url = _direct_discovery_landing_url(initial_url, instruction)
    preflight = await run_browser_preflight(
        mcp=mcp,
        initial_url=discovery_url,
        stage_name="Case split discovery",
        settle_seconds=10,
    )
    if discovery_url != initial_url:
        preflight.steps.append("根据当前政务门户需求直接打开工作台；未复用历史路径或路由资产。")
    normalized_auth_strategy = auth_strategy.strip().lower()
    if normalized_auth_strategy in {"password_login", "username_password"}:
        for attempt in range(3):
            if _snapshot_looks_like_login_form(preflight.snapshot_text):
                break
            preflight.steps.append(f"登录页面尚未稳定，正在继续等待（{attempt + 1}/3）。")
            readiness = await run_browser_preflight(
                mcp=mcp,
                initial_url=None,
                stage_name="Case split login readiness",
                settle_seconds=5,
            )
            preflight.steps.extend(readiness.steps)
            if readiness.snapshot_text:
                preflight.snapshot_text = readiness.snapshot_text
    if (
        normalized_auth_strategy in {"password_login", "username_password"}
        and _snapshot_looks_like_login_form(preflight.snapshot_text)
    ):
        if not os.getenv("TEST_USERNAME") or not os.getenv("TEST_PASSWORD"):
            return PageDiscoveryResult(
                success=False,
                summary="登录信息不完整，已停止拆分。",
                login_status="blocked",
                blocked_reason="当前页面需要账号密码登录，但所选测试账号没有可用的用户名或密码。",
                steps=preflight.steps,
            )
        login_step = LoginWithFields(
            action="login_with_fields",
            captchaEnv="TEST_CAPTCHA" if os.getenv("TEST_CAPTCHA") else None,
            smsCodeEnv="TEST_SMS_CODE" if os.getenv("TEST_SMS_CODE") else None,
            otpEnv="TEST_OTP" if os.getenv("TEST_OTP") else None,
            mfaCodeEnv="TEST_MFA_CODE" if os.getenv("TEST_MFA_CODE") else None,
        )
        setup_steps: list[Any] = [login_step]
        if "政务门户" in instruction or "government portal" in instruction.lower():
            setup_steps.append(ClickText(action="click_text", text="政务门户"))
        setup_plan = action_plan_to_json(
            ActionPlan(steps=setup_steps, notes=["Case split login before discovery."])
        )
        setup = await execute_planner_setup_action_dsl(mcp, setup_plan)
        preflight.steps.extend(setup.steps)
        if setup.login_submitted and setup.post_setup_still_login:
            preflight.steps.append("首次登录未进入门户，正在刷新登录页并自动重试一次。")
            retry_preflight = await run_browser_preflight(
                mcp=mcp,
                initial_url=discovery_url,
                stage_name="Case split login retry",
                settle_seconds=5,
            )
            preflight.steps.extend(retry_preflight.steps)
            setup = await execute_planner_setup_action_dsl(mcp, setup_plan)
            preflight.steps.extend(setup.steps)
        if setup.snapshot_text:
            preflight.snapshot_text = setup.snapshot_text
        if not setup.login_submitted or setup.post_setup_still_login or setup.setup_blocked:
            return PageDiscoveryResult(
                success=False,
                summary="自动登录没有完成，已停止拆分。",
                login_status="blocked",
                blocked_reason=(
                    "自动登录未能进入系统，请在可见浏览器中检查输入框、验证码和登录后的页面跳转。"
                    + (f" 具体原因：{redact_sensitive_text(setup.warning)}" if setup.warning else "")
                ),
                steps=preflight.steps,
            )

    budget = _discovery_budget()
    graph = _build_graph(
        mcp.tools,
        provider_id,
        model_name,
        block_destructive_actions=True,
        max_tool_calls=budget,
        max_repeated_tool_calls=2,
        max_tool_failures=4,
        final_answer_instruction="Stop browsing and return the required page-facts JSON now. Use observed evidence only.",
    )
    initial_state = {
        "messages": [
            SystemMessage(content=DISCOVERY_SYSTEM_PROMPT),
            HumanMessage(
                content=_build_discovery_message(
                    instruction=instruction,
                    initial_url=discovery_url,
                    auth_strategy=auth_strategy,
                    secret_names=sorted(set(secret_names or [])),
                    initial_snapshot=preflight.snapshot_text,
                )
            ),
        ],
        "steps": [*preflight.steps],
    }
    final_state = await graph.ainvoke(initial_state, {"recursion_limit": max(30, budget * 2 + 8)})
    raw_output = redact_sensitive_text(_message_text(final_state["messages"][-1]).strip())
    repaired = False
    try:
        payload = json.loads(extract_json_candidate(raw_output))
        result = PageDiscoveryResult.model_validate(payload)
    except (json.JSONDecodeError, ValidationError, TypeError, ValueError):
        try:
            repair_output = await _repair_discovery_json(
                provider_id=provider_id,
                model_name=model_name,
                instruction=instruction,
                initial_url=initial_url,
                raw_output=raw_output,
                preflight_snapshot=preflight.snapshot_text,
                messages=list(final_state.get("messages", [])),
            )
            payload = json.loads(extract_json_candidate(repair_output))
            result = PageDiscoveryResult.model_validate(payload)
            raw_output = repair_output
            repaired = True
        except Exception:
            return PageDiscoveryResult(
                success=False,
                summary="页面探索已完成，但页面事实整理结果被截断。",
                login_status="blocked",
                blocked_reason="页面事实内容过长且自动整理未成功，请缩小需求范围后重试。",
                steps=[*preflight.steps, *list(final_state.get("steps", []))],
                raw_output=raw_output,
            )

    observation_parts = [preflight.snapshot_text]
    observation_parts.extend(
        _message_text(message)
        for message in final_state.get("messages", [])
        if isinstance(message, ToolMessage)
    )
    observation_corpus = _normalized_observation("\n".join(observation_parts))
    same_origin_pages = [page for page in result.pages if page.url and _same_origin(initial_url, page.url)]
    grounded_pages = [
        grounded
        for page in same_origin_pages
        if (grounded := _ground_page_in_observations(page, observation_corpus)) is not None
    ]
    removed_count = len(result.pages) - len(grounded_pages)
    result.pages = grounded_pages[:8]
    result.observed_capabilities = [
        item for item in result.observed_capabilities if _normalized_observation(item) in observation_corpus
    ][:30]
    result.steps = [*preflight.steps, *list(final_state.get("steps", []))]
    if repaired:
        result.steps.append("首次页面事实 JSON 被截断，已根据浏览器证据自动整理为完整的紧凑结果。")
    result.raw_output = raw_output
    if removed_count:
        result.steps.append(f"已忽略 {removed_count} 个缺少浏览器证据或不属于当前站点的页面事实。")
    if result.login_status == "blocked" or not result.success:
        result.success = False
        result.blocked_reason = result.blocked_reason or "登录或页面探索受阻，未生成猜测性用例。"
    elif not result.pages:
        result.success = False
        result.login_status = "blocked"
        result.blocked_reason = "没有获得可验证的同源页面事实，未生成猜测性用例。"
    return result
