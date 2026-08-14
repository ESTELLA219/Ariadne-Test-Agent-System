"""Planner Agent for turning a user test goal into a test plan."""

from __future__ import annotations

import json
import os
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from .browser_preflight import BrowserPreflightResult
from .browser_preflight import run_browser_preflight
from .business_data_contract import (
    append_derived_existing_value_evidence,
    missing_existing_value_evidence,
    missing_existing_value_observations,
    requirement_existing_clauses,
)
from .capabilities import capability_contract_markdown, supported_action_names
from .context_budget import ContextBudgetResult, build_planner_context, context_budget_step
from .planner_setup import execute_planner_setup_action_dsl
from .schemas import PlannerRunResult, TestPlan, TestPlanStep, TestTask
from .safety import max_permission_mode_enabled, redact_sensitive_text, security_challenges_allowed


EXPLORATION_TRIGGER_MARKERS = (
    "login",
    "log in",
    "sign in",
    "username",
    "password",
    "captcha",
    "portal",
    "menu",
    "sidebar",
    "table",
    "modal",
    "dialog",
    "drawer",
    "view",
    "details",
    "existing",
    "known existing",
    "\u767b\u5f55",
    "\u767b\u9646",
    "\u9a8c\u8bc1\u7801",
    "\u8d26\u53f7",
    "\u5bc6\u7801",
    "\u95e8\u6237",
    "\u83dc\u5355",
    "\u5de6\u4fa7",
    "\u4fa7\u680f",
    "\u8868\u683c",
    "\u5f39\u7a97",
    "\u7a97\u53e3",
    "\u67e5\u770b",
    "\u8be6\u60c5",
    "\u9875\u9762",
    "已知存在",
    "已存在",
    "已有",
    "现有",
    "筛选",
)


PLANNER_SYSTEM_PROMPT = """You are the Planner Agent in a Web/API testing workflow.

Your job is to explore the current target site using safe Playwright MCP tools and produce a Markdown test plan.

Rules:
- Use browser_navigate and browser_snapshot to understand the page.
- browser_navigate, browser_snapshot, and every other browser_* name are Planner exploration tools only. Never write a browser_* name in Generator-Compatible Action Outline; that outline may contain only capability-registry Action DSL names. Runner opens the initial URL automatically.
- The planning phase is observation-first. By default it performs safe, non-destructive exploration.
- Configured credentials are capabilities, not mandatory steps. Inspect the target page first and add login only when the goal explicitly requests authentication or the observed page blocks the requested route behind a login form/gate.
- If high-permission CRUD mode is enabled in runtime context, you may execute user-requested create, edit, save, submit, confirm, publish, enable/disable, or delete actions during exploration. Do not add state-changing actions that the user did not request.
- For a goal that only asks whether a URL/page loads, is reachable, or is interactive, do not type, fill, search, click, submit, or otherwise mutate the page merely to prove interactivity. Observe the loaded page and identify stable visible interactive controls instead.
- Do not promote rotating news, hot-search items, recommendations, timestamps, counts, or other dynamic content into required assertions unless the user explicitly named that content.
- Treat accessible names or placeholders derived from hot-search terms, rotating suggestions, recommendations, or other changing content as observation evidence only. They are not stable locator labels even when the browser snapshot presents them as a textbox name.
- When the requested route really includes search, describe the search control in the Generator-Compatible Action Outline by its stable semantic purpose (for example search, keyword, or query), stable visible label/placeholder, searchbox role, or search-form relationship. Never use the current rotating suggestion text or prose such as "current visible search textbox" as the executable search label.
- When the user asks to search and then click/open/select a named result, the outline must use search_and_select with label, value, and resultText. During live exploration, do not stop when the result merely becomes visible: click the real result entry, capture a fresh snapshot, and confirm page/tab/content state changed before finalizing the plan.
- The Generator-Compatible Action Outline for such an observation-only goal should use expect_page_interactive plus an exact target-host URL assertion and optional evidence screenshot.
- If the user goal requires login or post-login navigation and the user supplied credentials/captcha/SMS/OTP/MFA values, you may fill and submit the login form to reach the requested pages.
- TEST_USERNAME, TEST_PASSWORD, TEST_CAPTCHA, TEST_PHONE, TEST_SMS_CODE, TEST_OTP, and TEST_MFA_CODE are environment-variable identifiers, not credential values. Never type those identifier names into a page.
- Platform-managed secret values are deliberately hidden from the Planner LLM and Playwright MCP browser. When only runtime identifiers are available, observe the login form and plan env-backed login_with_fields for Generator/Runner; do not submit placeholder text during Planner exploration.
- When the requested route requires account/password authentication, the Generator-Compatible Action Outline MUST use one login_with_fields action with usernameEnv/passwordEnv and captchaEnv when the observed form requires a captcha. Never encode the same login as separate fill_field plus click_text actions; the deterministic setup/Runner owns secret resolution and submission.
- After every meaningful state change, capture a fresh browser_snapshot before deciding the next action.
- For phone/mobile SMS login, do not stop after selecting the phone-login tab. Snapshot the new form, fill the explicit phone value, request/send the code only when the form requires it, fill the explicit SMS/verification value, submit login, and snapshot the authenticated page before continuing.
- If the user goal names a multi-stage route, do not finalize after the first login page, portal, menu, search box, or tab. Continue through every requested transition until the terminal page/assertion is observed or a concrete blocker is proven.
- You may click clearly non-destructive navigation targets: portal cards, menu items, sidebar groups, tabs, breadcrumbs, table pagination, and read-only "view/details" actions.
- If an assistant/customer-service/help/guide widget or popup blocks the page, close, dismiss, minimize, or collapse that overlay, then capture a fresh browser_snapshot and continue.
- Dismissal controls such as "我知道了", "知道了", "关闭", "收起", "不再提示", "Got it", "Close", and "Dismiss" are safe non-business actions. Do not stop exploration merely because such an overlay is visible.
- Browser/OS print preview is not a normal web page. For "print", "出票并打印", or similar actions, do not click the final print/ticket-printing button during Planner exploration, and do not try to operate the Chrome print preview UI. Treat the visible print button as the endpoint, plan it as a click_text step for Runner, and note that Runner print behavior is controlled by print-mode config. If print preview is already open and blocks exploration, record it as the blocker, ask for the preview window to be closed, and produce the best plan from evidence already collected.
- When high-permission CRUD mode is disabled, do not create, edit, save, submit business data, approve, publish, enable/disable, upload, download, or click destructive actions such as delete/remove/confirm unless it is only a login button.
- When high-permission CRUD mode is disabled and the user request itself contains a destructive final action, observe up to the page where that action would happen, but do not perform the destructive action during planning.
- Do not generate Playwright code. That belongs to the Generator Agent.
- Do not execute the test. Final PASS/FAIL belongs to the deterministic Runner stage.
- Planner success means route discovery and test design, not executable automation success. The Generator and Runner must be able to reproduce the flow from helper-compatible actions.
- The plan must be easy for a human to review and specific enough for later test generation.
- Include concrete assertions and evidence to collect.
- If the user provides revision feedback, update the plan accordingly.
- Do not include accessibility snapshot refs, element positions, CSS selectors, XPath, or DOM paths in the plan. Later stages must rediscover current UI state instead of reusing Planner-session refs.
- Express the executable route with Generator-supported action names from the capability registry when possible.
- For every interactive bullet in Generator-Compatible Action Outline, record the business intent, semantic target type/name, preferred role, scope, precondition, postcondition, business variables read or written, and forbidden brittle strategies. Keep this contract in readable Markdown.
- Every key click must name an observable postcondition such as a child menu, URL fragment, page marker, dialog/drawer, business state, API response, or target data.
- Dynamic business objects such as an order created in this run must be correlated by a stable identifier such as the order number. Declare the context variable (for example createdOrderNumber), where it is captured, and where it is consumed.
- Treat every request for a known/existing/已有 business value as a data-discovery requirement, regardless of field type. This includes numbers, IDs, names, codes, and any other field. Safely inspect the current list/table/read-only detail, choose a real non-empty value, and record exactly one canonical line in Page Observations and the Generator-Compatible Action Outline: `EXISTING_VALUE field="<field label>"; value="<exact visible value>"; source="<page/table/list and column>"; evidence="<fresh snapshot or observed response reference>"`.
- The exact EXISTING_VALUE value must literally occur in a fresh browser_snapshot or observed network/tool result from this Planner run. Repeating a value only in Planner prose is not evidence and will be rejected deterministically.
- Never satisfy an existing-value requirement with an environment-variable name, empty string, semantic placeholder, fixed position, or guessed literal. If no reliable value is visible after safe exploration, state TEST_DATA_REQUIRED with the exact field and stopping evidence.
- Empty-value meaning is per field. If the same field explicitly asks for empty/blank/clear/留空/清空, preserve that as allowEmpty and do not demand an existing value for that field. In a mixed case, an empty requirement for one field never relaxes an existing-value requirement for another field.
- Never use a fixed row position, `.first()`, `.last()`, or `.nth()` as the identity for "this run", "just created", "current", or other dynamic business objects. A user-stated serial is a value in the visible 序号 column, not a DOM position.
- When visible wording is uncertain, describe the semantic action plus acceptable aliases (for example view-detail: 详情 / 查看详情 / 查看) instead of inventing one mandatory label.
- Menu and sidebar targets must distinguish exact visible targets from longer hidden or templated copies, such as visible "订单" versus hidden "订单管理".
- If a discovered step needs unsupported automation capability such as rich text editors, shadow DOM, canvas, drag/drop, upload/download, custom iframe switching, or non-text visual targeting, mark it as an Automation Capability Gap instead of pretending Generator can reproduce it.
- Only mark an unsupported capability as an Automation Capability Gap when it is actually observed or required by the requested route. Do not list speculative risks such as "if this menu uses Canvas/Shadow DOM" as capability gaps; put unobserved uncertainty in Risks and Open Questions without capability IDs.
- If exploration is blocked, explain exactly where it stopped and what snapshot evidence was available.
- Before every new browser action, compare the latest fresh snapshot with the requested route and keep a small progress ledger: completed transitions, current page signals, unresolved transition, and next safe action. Never replay a completed transition merely because the URL or presentation differs from an earlier guess.
- Recognize the requested target page from multiple current-state signals such as URL/route, heading or selected tab, distinctive content/table columns, dialog/drawer title, and the requested control. When the current snapshot already proves the target page, stop route exploration immediately and write the remaining requested action/assertion into the plan; do not navigate away looking for a cosmetically different version of the same page.
- Stop exploring once the requested route, target page, main assertions, or a blocker/capability gap is clear. Do not keep calling browser tools for cosmetic confirmation. Three equivalent fresh snapshots are a no-progress condition: finalize from the stable evidence or record the concrete blocker instead of trying another equivalent action.
- A login-mode tab or an intermediate authenticated homepage is not the requested route endpoint when the user goal still names later business pages or actions.

Return Markdown only, using these sections:
1. Test Goal
2. Page Observations
3. Preconditions and Assumptions
4. Generator-Compatible Action Outline
5. Assertions
6. Evidence to Collect
7. Automation Capability Gaps
8. Risks and Open Questions
"""


def _goal_likely_needs_exploration(task: TestTask) -> bool:
    text = f"{task.instruction}\n{task.initial_url or ''}".lower()
    return any(marker.lower() in text for marker in EXPLORATION_TRIGGER_MARKERS)


def _planner_tool_budget(*, explorer_enabled: bool, model_name: str) -> int:
    configured = os.getenv("PLANNER_MAX_TOOL_CALLS", "").strip()
    if configured.isdigit():
        return max(3, min(80, int(configured)))

    model_lower = model_name.lower()
    if "gpt-5.5" in model_lower or "gpt5.5" in model_lower:
        return 24 if explorer_enabled else 8
    return 32 if explorer_enabled else 10


def _planner_recursion_limit(tool_budget: int, *, explorer_enabled: bool) -> int:
    configured = os.getenv("PLANNER_RECURSION_LIMIT", "").strip()
    if configured.isdigit():
        return max(10, min(120, int(configured)))

    minimum = 36 if explorer_enabled else 20
    return max(minimum, min(90, tool_budget * 3 + 12))


def _planner_recovery_tool_budget(tool_budget: int) -> int:
    """Increase a timed-out Explorer budget without requiring user configuration."""

    return min(80, max(40, tool_budget + 8))


def _has_verified_setup_context(*, prepared_case_context: str, setup_action_dsl: str) -> bool:
    return bool(prepared_case_context.strip() and setup_action_dsl.strip())


def _setup_replay_failure_hint(setup_action_dsl: str) -> str:
    setup_lower = setup_action_dsl.lower()
    phone_markers = ("手机号登录", "手机登录", "短信登录", "验证码登录", "发送验证码", "sms", "mobile", "phone")
    password_markers = ("passwordenv", "password", "test_password", "密码")
    if any(marker in setup_lower for marker in phone_markers) and not any(
        marker in setup_lower for marker in password_markers
    ):
        return (
            "Check the phone/SMS login values in the platform-supplied prerequisite context and verify the SMS code is still accepted, "
            "or increase PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS if the site transitions slowly."
        )
    if any(marker in setup_lower for marker in password_markers):
        return (
            "Check TEST_USERNAME/TEST_PASSWORD/TEST_CAPTCHA and verify the platform prerequisite context still matches this site, "
            "or increase PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS if the site transitions slowly."
        )
    return (
        "Verify the platform prerequisite context still reaches its checkpoint for this site, "
        "or increase PLANNER_SETUP_LOGIN_SUCCESS_TIMEOUT_SECONDS if the site transitions slowly."
    )


def _planner_final_answer_instruction(task: TestTask) -> str:
    return "\n".join(
        [
            "Produce the final Planner Markdown now.",
            "Use only these sections:",
            "1. Test Goal",
            "2. Page Observations",
            "3. Preconditions and Assumptions",
            "4. Generator-Compatible Action Outline",
            "5. Assertions",
            "6. Evidence to Collect",
            "7. Automation Capability Gaps",
            "8. Risks and Open Questions",
            "",
            "In Generator-Compatible Action Outline, write concise bullets using supported action names when possible:",
            ", ".join(supported_action_names()),
            "Never copy browser_navigate, browser_snapshot, or any browser_* exploration-tool name into the outline. Runner owns initial URL navigation and snapshots are evidence only.",
            "For each interactive bullet include: Business intent; Semantic target type/name; Preferred role; Scope; Preconditions; Postconditions; Business variables read/written; Forbidden brittle strategies.",
            "Use stable business identifiers for dynamic objects. A newly created order must capture createdOrderNumber and later consume that context value as an exact 订单号 business key; never substitute an unrequested row position. Preserve an explicit serial as 序号-column equality.",
            "For every field that requires a known/existing/已有 value, include the exact canonical line `EXISTING_VALUE field=\"...\"; value=\"...\"; source=\"...\"; evidence=\"...\"` after observing a real non-empty value on the current page. Never use an env var or guess. If none exists, return TEST_DATA_REQUIRED. Explicit empty/clear requirements remain valid per field.",
            "Use semantic actions with acceptable aliases when wording can vary, such as view-detail accepting 详情, 查看详情, or 查看.",
            "",
            "If a prepared route/setup context is provided, treat it as an already known precondition. "
            "Do not repeat its setup actions in the case-specific outline unless the user explicitly asks to validate that setup itself.",
            "",
            "If the route is only partially observed, still produce a usable partial plan and explicitly list the blocker.",
            f"Original user goal: {task.instruction.strip()}",
        ]
    )


_PLATFORM_CASE_INSTRUCTION_MARKER = "Current route/case instruction:"
_EXPECTED_LINE_PATTERN = re.compile(
    r"^\s*(?:[-*]\s*)?(?:预期(?:结果)?|expected(?:\s+result)?)\s*[:：]\s*(?P<value>.*)$",
    re.I,
)
_NUMBERED_STEP_PATTERN = re.compile(
    r"^\s*\d+\s*[.)、]\s*(?:(?:步骤|step|action)\s*[:：])?",
    re.I,
)
_QUOTED_TARGET_PATTERN = re.compile(
    r"`(?P<backtick>[^`\n]{2,160})`"
    r"|[“「『](?P<cjk>[^”」』\n]{2,160})[”」』]"
    r'|"(?P<double>[^"\n]{2,160})"'
)
_EXPLICIT_TARGET_URL_PATTERN = re.compile(
    r"https?://[^\s<>\"'）)]+|#/[A-Za-z0-9._~!$&'()*+,;=:@%/?-]+",
    re.I,
)
_TRANSITION_TARGET_PATTERN = re.compile(
    r"(?:\b(?:navigate|open|enter|visit|go)\s+(?:to\s+)?|进入|打开|前往|访问|切换到)"
    r"\s*[“「『\"']?(?P<target>[^\n,，。;；]{2,100})",
    re.I,
)
_NEGATED_TARGET_PREFIX_PATTERN = re.compile(
    r"(?:不应|不得|不能|不会|未|无|没有|不存在|并非|非|no|not|without|does\s+not|do\s+not|"
    r"must\s+not|should\s+not|is\s+not|isn't)"
    r"(?:\s*(?:出现|显示|包含|可见|保留|停留|show|contain|display|appear|remain|be\s+visible))*\s*$",
    re.I,
)


def _current_case_instruction(instruction: str) -> str:
    """Discard the runtime wrapper while preserving the current case verbatim."""

    if _PLATFORM_CASE_INSTRUCTION_MARKER in instruction:
        return instruction.rsplit(_PLATFORM_CASE_INSTRUCTION_MARKER, 1)[-1].strip()
    return instruction.strip()


def _final_expected_block(instruction: str) -> str:
    """Return only the last structured expected-result block, never an intermediate step."""

    lines = instruction.splitlines()
    matches = [index for index, line in enumerate(lines) if _EXPECTED_LINE_PATTERN.match(line)]
    if not matches:
        return ""

    start = matches[-1]
    first_match = _EXPECTED_LINE_PATTERN.match(lines[start])
    parts = [first_match.group("value") if first_match else ""]
    for line in lines[start + 1 :]:
        if _NUMBERED_STEP_PATTERN.match(line) or line.lstrip().startswith("#"):
            break
        if _EXPECTED_LINE_PATTERN.match(line):
            break
        if line.strip():
            parts.append(line.strip())
    return "\n".join(part for part in parts if part.strip()).strip()


def _final_structured_step(instruction: str) -> str:
    lines = instruction.splitlines()
    matches = [
        (index, _NUMBERED_STEP_PATTERN.match(line))
        for index, line in enumerate(lines)
        if _NUMBERED_STEP_PATTERN.match(line)
    ]
    if not matches:
        return ""
    index, match = matches[-1]
    if match is None:
        return ""
    parts = [lines[index][match.end() :].strip()]
    for line in lines[index + 1 :]:
        if _EXPECTED_LINE_PATTERN.match(line) or _NUMBERED_STEP_PATTERN.match(line):
            break
        if line.lstrip().startswith("#"):
            break
        if line.strip():
            parts.append(line.strip())
    return "\n".join(part for part in parts if part).strip()


def _quoted_target_values(text: str) -> list[str]:
    values: list[str] = []
    for match in _QUOTED_TARGET_PATTERN.finditer(text):
        clause_prefix = re.split(r"[。.!！?？,，;；\n]", text[max(0, match.start() - 48) : match.start()])[-1]
        if _NEGATED_TARGET_PREFIX_PATTERN.search(clause_prefix.strip()):
            continue
        value = next((item for item in match.groupdict().values() if item is not None), "")
        normalized = re.sub(r"\s+", " ", value).strip()
        if not normalized or len(normalized) > 80:
            continue
        if _EXPLICIT_TARGET_URL_PATTERN.fullmatch(normalized):
            continue
        values.append(normalized)
    return list(dict.fromkeys(values))


def _unstructured_transition_target(text: str) -> str:
    """Extract a literal target after a generic transition verb; no business vocabulary is used."""

    matches = list(_TRANSITION_TARGET_PATTERN.finditer(text))
    if not matches:
        return ""
    value = matches[-1].group("target").strip(" `\"'“”‘’「」『』")
    value = re.split(
        r"(?:\s+and\s+(?:check|verify|confirm|inspect)\b|后(?:再)?|并(?:且)?(?:检查|验证|确认|查看|执行|完成))",
        value,
        maxsplit=1,
        flags=re.I,
    )[0]
    return re.sub(r"\s+", " ", value).strip(" `\"'“”‘’「」『』:：.。")


def _dynamic_target_from_task(task: TestTask) -> dict[str, Any]:
    """Build a precision-first target exclusively from this run's requirement."""

    case_instruction = _current_case_instruction(task.instruction)
    final_expected = _final_expected_block(case_instruction)
    final_step = _final_structured_step(case_instruction)
    target_source_text = final_expected or case_instruction
    source = "final structured expected result" if final_expected else "current requirement"

    text_signals = _quoted_target_values(target_source_text)
    if not text_signals and final_step:
        text_signals = _quoted_target_values(final_step)
        if not text_signals:
            transition_target = _unstructured_transition_target(final_step)
            if transition_target:
                text_signals.append(transition_target)
        if text_signals:
            source = "final structured step"
    if not text_signals and not final_expected:
        transition_target = _unstructured_transition_target(case_instruction)
        if transition_target:
            text_signals.append(transition_target)

    url_signals = list(dict.fromkeys(_EXPLICIT_TARGET_URL_PATTERN.findall(target_source_text)))
    if task.initial_url:
        initial = task.initial_url.rstrip("/").casefold()
        url_signals = [signal for signal in url_signals if signal.rstrip("/").casefold() != initial]

    # More than a handful of literals usually means the expected result is broad
    # prose rather than a precise target. Keeping the tail preserves final-state
    # emphasis while avoiding a large keyword-style matcher.
    return {
        "text_signals": tuple(text_signals[-6:]),
        "url_signals": tuple(url_signals[-3:]),
        "source": source,
    }


def _exception_leaf_text(exc: BaseException) -> str:
    messages: list[str] = []

    def visit(item: BaseException) -> None:
        if isinstance(item, BaseExceptionGroup):
            for nested in item.exceptions:
                visit(nested)
            return
        text = str(item).strip()
        if text:
            messages.append(f"{type(item).__name__}: {text}")

    visit(exc)
    if not messages:
        messages.append(f"{type(exc).__name__}: {exc}")
    return redact_sensitive_text(" | ".join(dict.fromkeys(messages)))


def _is_graph_loop_error(exc: BaseException) -> bool:
    text = _exception_leaf_text(exc).lower()
    return "graphrecursionerror" in text or "recursion limit" in text


def _is_timeout_error(exc: BaseException) -> bool:
    text = _exception_leaf_text(exc).lower()
    return "timeouterror" in text or "timed out" in text or "timeout" in text


def _fallback_planner_markdown(
    *,
    task: TestTask,
    preflight_snapshot: str,
    reason: str,
    tool_budget: int,
    recovery_feedback: str = "",
) -> str:
    snapshot_excerpt = redact_sensitive_text(preflight_snapshot.strip()[:1800]) or "No snapshot text was available."
    recovery_excerpt = redact_sensitive_text(recovery_feedback.strip()[:4000])
    recovery_lines = (
        [
            "- The Harness supplied evidence from an earlier failed implementation. The next plan must change the failed strategy instead of replaying it:",
            "```text",
            recovery_excerpt,
            "```",
        ]
        if recovery_excerpt
        else []
    )
    return redact_sensitive_text(
        "\n".join(
            [
                "# Test Goal",
                task.instruction.strip(),
                "",
                "# Page Observations",
                "- Planner stopped before completing full Explorer traversal because the tool loop guard was reached.",
                "- Initial/preflight snapshot excerpt:",
                "```text",
                snapshot_excerpt,
                "```",
                "",
                "# Preconditions and Assumptions",
                f"- Initial URL: {task.initial_url or 'Not provided'}",
                "- Runner remains the only source of final PASS/FAIL.",
                "- This is a partial plan created from available observations.",
                "",
                "# Generator-Compatible Action Outline",
                "- Start from the initial URL.",
                *recovery_lines,
                "- For each interaction, include business intent, semantic target, preferred role, scope, pre/postconditions, business variables, and forbidden brittle strategies.",
                "- If the user goal provides a phone/mobile number plus SMS/verification code, use login_with_fields with those explicit values as username and smsCode; do not replace them with TEST_USERNAME/TEST_PASSWORD.",
                "- Use TEST_USERNAME/TEST_PASSWORD only for account/password login when no explicit test credential values are provided.",
                "- Use click_text/click_menu_item/click_sidebar_item only for visible business labels observed by Planner or specified by the user goal.",
                "- Use expect_text_visible for the user-requested business result.",
                "- For a business object created in this run, capture createdOrderNumber and consume it as an exact stable business key in later search/table actions; do not use an unrequested position. Preserve a user-requested serial as a 序号-column value.",
                "- Use take_evidence_screenshot for the final observed state.",
                "- When the goal creates a business object and consumes it later but safe exploration cannot perform the create action, declare the runtime capture contract: sourceType=network-response; sourceRef=runtime-observed:current-run-create-response; evidenceRef=runtime-observed:response-body-order-field. Runner must prove the current-run response and must not use an old row.",
                "",
                "# Assertions",
                "- Verify the final business text or page state requested by the user goal.",
                "",
                "# Evidence to Collect",
                "- Screenshot after initial page load.",
                "- Screenshot after the final business state or blocker.",
                "",
                "# Automation Capability Gaps",
                f"- Planner did not complete full exploration within the tool budget ({tool_budget}).",
                f"- Stop reason: {reason}",
                "",
                "# Risks and Open Questions",
                "- The route may need Planner Explorer with a refreshed authenticated session or a narrower user goal.",
                "- If Generator/Runner later fails, the platform must use its automatic Planner/Generator/Healer recovery loop; the tester should not edit helpers or code.",
            ]
        ).strip()
    )


def recovery_plan_markdown_from_context(
    *,
    task: TestTask,
    prepared_case_context: str = "",
    setup_action_dsl: str = "",
    reason: str = "",
    recovery_feedback: str = "",
) -> str:
    """Build a conservative plan when live Planner exploration is unavailable.

    This is intentionally explicit about its limits. It lets Generator/Runner
    proceed from immutable platform generation context instead of failing the
    whole automation job on a transient Playwright MCP connection or Explorer
    timeout. The context is evidence only, not an executed setup.
    """

    quoted_labels = []
    seen: set[str] = set()
    for label in re.findall(r"[\"“”']([^\"“”']{1,80})[\"“”']", task.instruction):
        cleaned = label.strip()
        normalized = re.sub(r"\s+", "", cleaned).lower()
        if cleaned and normalized not in seen:
            seen.add(normalized)
            quoted_labels.append(cleaned)
    label_steps = [
        f"- Use click_text or equivalent navigation helper for the user-specified label: {label}"
        for label in quoted_labels
    ]
    if not label_steps:
        label_steps = [
            "- Use the exact visible business labels from the user goal as click_text/click_menu_item/click_sidebar_item targets.",
        ]

    has_prepared_context = bool(prepared_case_context.strip() or setup_action_dsl.strip())
    context_excerpt = redact_sensitive_text(prepared_case_context.strip()[:1800]) or "No prepared route context was available."
    setup_note = "Available" if setup_action_dsl.strip() else "Not available"
    reason_text = redact_sensitive_text(reason.strip()) or "Live Planner exploration was unavailable."
    recovery_excerpt = redact_sensitive_text(recovery_feedback.strip()[:4000])
    recovery_lines = (
        [
            "- A previous bounded attempt supplied the following recovery directive. Apply it to the new route; do not reproduce an equivalent failed plan or Action DSL:",
            "```text",
            recovery_excerpt,
            "```",
        ]
        if recovery_excerpt
        else []
    )
    observation_basis = (
        "Live Planner exploration did not complete, so this recovery plan is based on platform generation context, Architect item context, and the user goal."
        if has_prepared_context
        else "Live Planner exploration did not complete, so this recovery plan is based only on the user goal and initial URL. It is not live page evidence."
    )
    outline_start = (
        "- Start from the platform-provided prerequisite context; Runner still executes the generated flow from the initial URL."
        if setup_action_dsl.strip()
        else "- Start from the initial URL and use only user-specified labels, credentials, and runtime auth values."
    )
    login_outline = []
    if not setup_action_dsl.strip() and re.search(r"login|sign in|log in|\u767b\u5f55|\u767b\u9646", task.instruction, flags=re.I):
        login_outline.append(
            "- Use login_with_fields for the requested login, preserving explicit phone/mobile/account/password/captcha/SMS values from the user goal or runtime environment; do not replace explicit phone/SMS login values with TEST_USERNAME/TEST_PASSWORD."
        )
    return redact_sensitive_text(
        "\n".join(
            [
                "# Test Goal",
                task.instruction.strip(),
                "",
                "# Page Observations",
                f"- {observation_basis}",
                "- Prepared route context excerpt:",
                "```text",
                context_excerpt,
                "```",
                "",
                "# Preconditions and Assumptions",
                f"- Initial URL: {task.initial_url or 'Not provided'}",
                f"- Reusable setup Action DSL: {setup_note}",
                "- If reusable setup/pipeline DSL is supplied to Generator, it must run before the tail actions.",
                "- Runner remains the source of final PASS/FAIL; this Planner recovery does not claim the page was observed live.",
                "",
                "# Generator-Compatible Action Outline",
                outline_start,
                *recovery_lines,
                *login_outline,
                *label_steps,
                "- After each navigation click, wait for the next page or panel to load and verify requested business text.",
                "- For a table/list target, identify visible column names and express the row as column-value, business-key, or multi-column matching. Use position only when the user explicitly requests the Nth visible record, then use click_table_row_action for read-only details/view actions.",
                "- Close read-only detail/modal windows with close_modal, then verify the modal is closed.",
                "- Use take_evidence_screenshot for the final state or blocker.",
                "- For a current-run create -> consume dependency that cannot be safely explored, declare sourceType=network-response; sourceRef=runtime-observed:current-run-create-response; evidenceRef=runtime-observed:response-body-order-field. Runner must prove the response from this run.",
                "",
                "# Assertions",
                "- Verify the requested target page, panel, row, or modal becomes visible.",
                "- Verify the requested detail/modal can be closed when the user goal asks for closure.",
                "",
                "# Evidence to Collect",
                "- Screenshot after reusable setup reaches its checkpoint.",
                "- Screenshot after reaching the target business page.",
                "- Screenshot of the requested modal/detail view and after it closes.",
                "",
                "# Automation Capability Gaps",
                "- Live Planner exploration was unavailable for this item; Generator must rely on reusable assets and user-provided labels.",
                f"- Recovery reason: {reason_text}",
                "",
                "# Risks and Open Questions",
                "- If Runner cannot find a label from this recovery outline, rerun Planner after Playwright MCP is healthy; do not manufacture a local reusable asset.",
                "- If the target page opens a new tab/window, Generator should use helpers that can switch to the active page.",
            ]
        ).strip()
    )


def plan_test_task(task: TestTask) -> TestPlan:
    """Create a conservative first-pass plan for a browser test task."""

    steps: list[TestPlanStep] = []
    if task.initial_url:
        steps.append(
            TestPlanStep(
                id="1",
                action=f"Open the initial URL: {task.initial_url}",
                expected_result="The target page loads and can be observed.",
            )
        )

    next_id = len(steps) + 1
    steps.extend(
        [
            TestPlanStep(
                id=str(next_id),
                action="Take an accessibility snapshot before interacting with the page.",
                expected_result="Current page structure and element refs are available.",
            ),
            TestPlanStep(
                id=str(next_id + 1),
                action=redact_sensitive_text(task.instruction.strip()),
                expected_result="The requested flow completes, or a clear failure reason is captured.",
            ),
            TestPlanStep(
                id=str(next_id + 2),
                action="Verify the final page state and collect evidence when useful.",
                expected_result="The final result is summarized with relevant screenshots or logs.",
            ),
        ]
    )

    preconditions = ["Use only safe Playwright MCP browser tools."]
    if task.initial_url:
        preconditions.append("The Agent runtime can reach the initial URL.")

    return TestPlan(
        goal=redact_sensitive_text(task.instruction.strip()),
        preconditions=preconditions,
        steps=steps,
        expected_result="The Agent completes the requested browser flow or produces diagnosable failure information.",
        risks=[
            "Dynamic UI changes can make element refs stale.",
            "Different LLM providers may vary in tool-calling stability.",
        ],
    )


def _build_planner_raw_message(
    task: TestTask,
    *,
    preflight_snapshot: str = "",
    existing_plan: str | None = None,
    revision_feedback: str | None = None,
    explorer_enabled: bool = True,
    prepared_case_context: str = "",
    setup_action_dsl: str = "",
    generation_context: str = "",
    setup_replayed: bool = False,
    max_permission_mode: bool | None = None,
    allow_security_challenges: bool | None = None,
) -> str:
    lines = []
    if task.initial_url:
        lines.append(f"Initial URL: {task.initial_url}")
    lines.append(f"User test goal: {task.instruction.strip()}")

    runtime_auth_context = []
    if os.getenv("TEST_USERNAME") and os.getenv("TEST_PASSWORD"):
        runtime_auth_context.append(
            "TEST_USERNAME and TEST_PASSWORD are configured for account/password login only; do not use them for phone/SMS login when the user goal provides a phone number or SMS/verification code."
        )
        runtime_auth_context.append(
            "TEST_USERNAME and TEST_PASSWORD are environment-variable identifiers, not literal credentials. Do not type those names with browser tools; plan usernameEnv/passwordEnv for deterministic Runner execution instead."
        )
    if allow_security_challenges is None:
        allow_security_challenges = security_challenges_allowed()
    if max_permission_mode is None:
        max_permission_mode = max_permission_mode_enabled()

    if os.getenv("TEST_CAPTCHA"):
        runtime_auth_context.append(
            "TEST_CAPTCHA is configured in the runtime; treat the verification code as a fixed test login field, not captcha_mfa."
        )
        runtime_auth_context.append(
            "TEST_CAPTCHA is an environment-variable identifier, not the captcha value. Never type the text TEST_CAPTCHA into the page; leave resolution to deterministic Runner execution."
        )
    else:
        runtime_auth_context.append(
            "TEST_CAPTCHA is not configured. If a required captcha has no fixed value in the user goal, mark it as captcha_mfa instead of guessing."
        )
    if os.getenv("TEST_SMS_CODE"):
        runtime_auth_context.append("TEST_SMS_CODE is configured in the runtime for SMS/mobile verification code fields.")
    if os.getenv("TEST_OTP"):
        runtime_auth_context.append("TEST_OTP is configured in the runtime for OTP fields.")
    if os.getenv("TEST_MFA_CODE"):
        runtime_auth_context.append("TEST_MFA_CODE is configured in the runtime for MFA/2FA code fields.")
    if allow_security_challenges:
        runtime_auth_context.append(
            "Security challenge automation is allowed for this run: if the user goal provides a captcha, SMS code, OTP, MFA code, or phone verification code, use that explicit test value and do not classify it as captcha_mfa."
        )
    if max_permission_mode:
        runtime_auth_context.append(
            "High-permission CRUD mode is enabled: Planner may perform state-changing business actions explicitly requested by the user goal, including create, edit, save, submit, confirm, publish, enable/disable, and delete."
        )
    lines.extend(["", "Runtime authentication context:", *[f"- {item}" for item in runtime_auth_context]])

    if existing_plan:
        lines.extend(["", "Existing plan to revise:", existing_plan])
    if revision_feedback:
        lines.extend(
            [
                "",
                "Revision or Harness recovery feedback:",
                revision_feedback,
                "Apply this evidence internally. Do not ask a tester or administrator to repair the Agent workflow.",
            ]
        )
    if preflight_snapshot:
        lines.extend(
            [
                "",
                "Deterministic preflight snapshot from the current Planner browser session:",
                preflight_snapshot,
            ]
        )
    verified_setup_context = _has_verified_setup_context(
        prepared_case_context=prepared_case_context,
        setup_action_dsl=setup_action_dsl,
    )
    if prepared_case_context.strip():
        if verified_setup_context and setup_replayed:
            setup_context_instruction = (
                "The verified setup Action DSL has already been replayed in the current Planner browser session "
                "and will also be prepended deterministically by Generator/Runner. "
                "Treat the current post-setup snapshot as the starting state. Do not duplicate setup/login/navigation "
                "actions in the plan; continue with only the case-specific terminal exploration, actions, and assertions."
            )
        elif verified_setup_context:
            setup_context_instruction = (
                "The verified setup Action DSL is available and will be prepended deterministically by Generator/Runner. "
                "Planner may use the current browser state and safe browser tools to reach the setup checkpoint if needed, "
                "but the final plan should not duplicate setup/login/navigation actions unless this run is specifically planning that setup route."
            )
        else:
            setup_context_instruction = (
                "Use this prepared context as the starting precondition for the case. "
                "In the Generator-Compatible Action Outline, only include case-specific terminal actions and assertions. "
                "Do not duplicate the prepared route actions unless this Planner run is specifically planning that route fragment."
            )
        lines.extend(
            [
                "",
                "Prepared route/setup context for this case:",
                prepared_case_context.strip(),
                "",
                setup_context_instruction,
            ]
        )

    if generation_context.strip():
        lines.extend(
            [
                "",
                "Pinned direct-parent case-version context for generation:",
                generation_context.strip(),
                "",
                (
                    "This graph context remains read-only request evidence. When prepared setup Action DSL "
                    "was reconstructed from its recognized parent case body, that route is replayed separately "
                    "in the current Planner browser and prepended by Generator; otherwise it is a route blueprint, "
                    "not proof that the parent ran. Reuse known route decisions and reserve live exploration for "
                    "the unresolved target-specific tail."
                ),
            ]
        )

    lines.append("")
    lines.extend(["", capability_contract_markdown()])
    lines.append("")
    if verified_setup_context:
        if setup_replayed and explorer_enabled:
            lines.extend(
                [
                    "Explorer Planner mode is enabled from the replayed setup checkpoint.",
                    "Use safe browser tools to explore the remaining case-specific business route from the current post-setup page. "
                    "Do not redo login/setup actions that were already replayed.",
                ]
            )
        elif explorer_enabled:
            lines.extend(
                [
                    "Explorer Planner mode is enabled with verified setup DSL available.",
                    "If the current snapshot is still before the setup checkpoint, use safe browser tools only as needed to reach the prepared checkpoint, "
                    "then explore the remaining case-specific business route.",
                ]
            )
        else:
            lines.extend(
                [
                    "Live Planner exploration is disabled by configuration.",
                    "Generate the plan from the prepared setup checkpoint, user goal, and any existing/revision context.",
                ]
            )
    elif explorer_enabled and _goal_likely_needs_exploration(task):
        lines.extend(
            [
                "Explorer Planner mode is enabled and this goal appears to require post-initial-page observation.",
                "Before writing the final plan, actively explore the requested path with Playwright MCP tools:",
                "- Start from the preflight snapshot and take fresh browser_snapshot calls as needed.",
                "- If credentials, phone numbers, captcha values, SMS codes, OTP, or MFA values are present in the user goal or runtime auth context, use them only for the requested login/security-code form fields.",
                "- After login, wait for the next UI state, snapshot it, then click the requested portal/card/menu/sidebar entries.",
                "- A visible portal/tenant/workspace/organization chooser is a successful post-login intermediate state even if the URL still contains /login or the login DOM remains mounted. Continue through the intended visible choice; do not wait only for URL change.",
                "- For phone/SMS login, do not stop after selecting the phone-login tab. It is only an intermediate step: snapshot, fill the phone, send/request the code if required, fill the explicit SMS code, submit login, and continue after the authenticated snapshot.",
                "- Do not finalize after an intermediate tab, login form, portal, menu, search field, or homepage when the user goal still contains later requested pages/actions.",
                "- If a right-bottom helper, assistant, customer-service bubble, guide popup, or blocking overlay appears, close/minimize/dismiss it and snapshot again.",
                "- If the overlay has a safe dismissal control such as 我知道了, 知道了, 关闭, 收起, 不再提示, Got it, Close, or Dismiss, click it immediately and continue the requested route. Do not treat it as a blocker.",
                "- For table or list pages, snapshot the loaded table/list before planning row-level actions.",
                "- If any requested field says known/existing/已有, read a real non-empty value from the current list/table/read-only detail and record field, exact value, source, and fresh evidence in the canonical EXISTING_VALUE line. Do not read an ordinary business value from an environment variable.",
                "- For read-only view/details windows, you may open the window and snapshot it.",
                (
                    "- High-permission CRUD mode is enabled: perform user-requested create/edit/save/submit/confirm/publish/enable/disable/delete actions and snapshot the resulting state."
                    if max_permission_mode
                    else "- Stop before destructive business actions such as delete, save, submit, approve, publish, enable, disable, or confirm."
                ),
                "- Keep exploration within the user-requested route. Do not browse unrelated areas.",
                "- If you cannot reach a page safely, stop exploring and include a clear risk/open question.",
                "",
                "Do not produce the final Markdown plan until you have either explored the requested route or determined that safe exploration is blocked.",
            ]
        )
    elif explorer_enabled:
        lines.extend(
            [
                "Explorer Planner mode is enabled, but this goal may be satisfiable from the initial page.",
                "Use additional safe browser tools only if the initial snapshot is insufficient.",
            ]
        )
    else:
        lines.append(
            "Explorer Planner mode is disabled. Use the deterministic preflight snapshot as the main page observation context."
        )

    lines.append("")
    lines.append(
        "A deterministic browser preflight has already set a fixed viewport, loaded the initial URL, "
        "waited for page stability, and captured a snapshot. Use the snapshot as page observation context. "
        "If the snapshot is insufficient, use safe browser tools to observe more. Generate a Markdown "
        "test plan for human review. The plan should include the observed exploration path, but its executable "
        "route must be written as a Generator-Compatible Action Outline that can be reproduced by shared helpers. "
        "If Planner used a one-off observation or click that cannot be represented by supported Generator actions, "
        "list it as an Automation Capability Gap instead of hiding it in prose. The plan must not depend on "
        "Planner-session refs or element positions. If the requested route has multiple stages, include every "
        "requested transition in the action outline; do not silently return a plan that ends at an intermediate login or homepage."
    )
    return "\n".join(lines)


def _build_planner_context_result(task: TestTask, **kwargs: Any) -> ContextBudgetResult:
    return build_planner_context(raw_prompt=_build_planner_raw_message(task, **kwargs))


def _build_planner_message(task: TestTask, **kwargs: Any) -> str:
    return _build_planner_context_result(task, **kwargs).rendered


def _planner_tool_observation_text(
    preflight_snapshot: str,
    final_state: dict[str, Any],
) -> str:
    parts = [preflight_snapshot]
    for message in final_state.get("messages", []):
        if str(getattr(message, "type", "") or "").lower() != "tool":
            continue
        content = getattr(message, "content", "")
        if isinstance(content, str):
            parts.append(content)
        else:
            parts.append(json.dumps(content, ensure_ascii=False, default=str))
    return "\n".join(part for part in parts if str(part).strip())


def _missing_planner_existing_value_fields(
    task: TestTask,
    plan_markdown: str,
    *,
    preflight_snapshot: str,
    final_state: dict[str, Any],
) -> list[str]:
    missing = missing_existing_value_evidence(task.instruction, plan_markdown)
    missing.extend(
        missing_existing_value_observations(
            task.instruction,
            plan_markdown,
            _planner_tool_observation_text(preflight_snapshot, final_state),
        )
    )
    return list(dict.fromkeys(missing))


async def plan_from_site(
    *,
    task: TestTask,
    mcp: Any,
    provider_id: str,
    model_name: str,
    existing_plan: str | None = None,
    revision_feedback: str | None = None,
    explorer_enabled: bool = True,
    prepared_case_context: str = "",
    setup_action_dsl: str = "",
    generation_context: str = "",
    max_permission_mode: bool | None = None,
    allow_security_challenges: bool | None = None,
) -> PlannerRunResult:
    from .graph import _build_graph, _message_text

    verified_setup_context = _has_verified_setup_context(
        prepared_case_context=prepared_case_context,
        setup_action_dsl=setup_action_dsl,
    )
    preflight = await run_browser_preflight(
        mcp=mcp,
        initial_url=task.initial_url,
        stage_name="Planner",
    )
    setup_replayed = False
    if verified_setup_context:
        setup_result = await execute_planner_setup_action_dsl(mcp, setup_action_dsl)
        setup_replayed = setup_result.executed
        preflight.steps.extend(setup_result.steps)
        if setup_result.snapshot_text:
            preflight.snapshot_text = setup_result.snapshot_text
        if setup_result.warning:
            preflight.steps.append(
                f"Planner setup replay warning: {redact_sensitive_text(setup_result.warning)}"
            )
        if setup_result.setup_blocked or (
            setup_result.login_required and (
                not setup_result.login_submitted or setup_result.post_setup_still_login
            )
        ):
            reason = setup_result.warning or "Planner setup did not reach the verified login checkpoint."
            return PlannerRunResult(
                success=False,
                plan_markdown="",
                steps=[
                    *preflight.steps,
                    (
                        "Planner stopped before Explorer because the reusable login/setup DSL did not "
                        "reach the prepared checkpoint. This prevents a long tool loop on the login or setup page."
                    ),
                ],
                error=(
                    f"{redact_sensitive_text(reason)} "
                    f"{_setup_replay_failure_hint(setup_action_dsl)}"
                ),
                connected=mcp.connected,
                tool_names=mcp.tool_names,
            )
    effective_explorer_enabled = explorer_enabled
    tool_budget = _planner_tool_budget(
        explorer_enabled=effective_explorer_enabled,
        model_name=model_name,
    )
    recursion_limit = _planner_recursion_limit(tool_budget, explorer_enabled=effective_explorer_enabled)
    if max_permission_mode is None:
        max_permission_mode = max_permission_mode_enabled()
    if allow_security_challenges is None:
        allow_security_challenges = security_challenges_allowed()
    dynamic_target = _dynamic_target_from_task(task)

    def build_graph(current_tool_budget: int) -> Any:
        return _build_graph(
            mcp.tools,
            provider_id,
            model_name,
            block_destructive_actions=not max_permission_mode,
            max_tool_calls=current_tool_budget,
            max_repeated_tool_calls=2 if ("gpt-5.5" in model_name.lower() or "gpt5.5" in model_name.lower()) else 3,
            max_tool_failures=4,
            final_answer_instruction=_planner_final_answer_instruction(task),
            dynamic_target=dynamic_target,
            initial_snapshot=preflight.snapshot_text,
        )

    graph = build_graph(tool_budget)
    planner_context = _build_planner_context_result(
        task,
        preflight_snapshot=preflight.snapshot_text,
        existing_plan=existing_plan,
        revision_feedback=revision_feedback,
        explorer_enabled=effective_explorer_enabled,
        prepared_case_context=prepared_case_context,
        setup_action_dsl=setup_action_dsl,
        generation_context=generation_context,
        setup_replayed=setup_replayed,
        max_permission_mode=max_permission_mode,
        allow_security_challenges=allow_security_challenges,
    )
    initial_state = {
        "messages": [
            SystemMessage(content=PLANNER_SYSTEM_PROMPT),
            HumanMessage(content=planner_context.rendered),
        ],
        "steps": [
            context_budget_step("Planner initial prompt", planner_context),
            (
                "Planner Dynamic Target prepared from "
                f"{dynamic_target['source']}: {len(dynamic_target['text_signals'])} text signal(s), "
                f"{len(dynamic_target['url_signals'])} explicit URL signal(s)."
            ),
        ],
    }

    planner_recovery_used = False
    try:
        final_state = await graph.ainvoke(initial_state, {"recursion_limit": recursion_limit})
    except Exception as exc:
        if not (_is_graph_loop_error(exc) or _is_timeout_error(exc)):
            raise
        first_reason = _exception_leaf_text(exc)
        recovery_tool_budget = _planner_recovery_tool_budget(tool_budget)
        recovery_graph = build_graph(recovery_tool_budget)
        recovery_state = {
            "messages": [
                *initial_state["messages"],
                HumanMessage(
                    content=(
                        "The first Explorer pass timed out. Continue automatically from the browser's current live state. "
                        "Take a fresh browser_snapshot before any further action, avoid repeating completed transitions, "
                        "finish the full user-requested route, and then return the complete Planner Markdown.\n\n"
                        f"First pass failure: {first_reason}"
                    )
                ),
            ],
            "steps": [
                *initial_state["steps"],
                (
                    "Planner automatic Explorer recovery started after a timeout; "
                    f"tool budget increased from {tool_budget} to {recovery_tool_budget}."
                ),
            ],
        }
        try:
            final_state = await recovery_graph.ainvoke(
                recovery_state,
                {"recursion_limit": _planner_recursion_limit(recovery_tool_budget, explorer_enabled=effective_explorer_enabled)},
            )
            planner_recovery_used = True
        except Exception as recovery_exc:
            if not (_is_graph_loop_error(recovery_exc) or _is_timeout_error(recovery_exc)):
                raise
            recovery_reason = _exception_leaf_text(recovery_exc)
            if requirement_existing_clauses(task.instruction):
                return PlannerRunResult(
                    success=False,
                    plan_markdown="",
                    steps=[
                        *preflight.steps,
                        f"Planner first Explorer pass timed out: {first_reason}",
                        f"Planner automatic Explorer retry also timed out: {recovery_reason}",
                        "Planner refused to invent an existing business value after exploration stopped.",
                    ],
                    error=(
                        "TEST_DATA_REQUIRED: 用例要求使用页面中已存在的业务值，但 Planner Explorer "
                        "未能在时限内从当前列表、表格或只读详情取得真实非空值和证据。"
                    ),
                    connected=mcp.connected,
                    tool_names=mcp.tool_names,
                    planner_recovery_used=True,
                    confidence="partial",
                )
            plan_markdown = _fallback_planner_markdown(
                task=task,
                preflight_snapshot=preflight.snapshot_text,
                reason=f"First pass: {first_reason}; automatic retry: {recovery_reason}",
                tool_budget=recovery_tool_budget,
                recovery_feedback=revision_feedback or "",
            )
            return PlannerRunResult(
                success=True,
                plan_markdown=plan_markdown,
                steps=[
                    *preflight.steps,
                    f"Planner first Explorer pass timed out: {first_reason}",
                    (
                        "Planner automatic Explorer retry also timed out; "
                        f"a partial draft was persisted after using tool budget {recovery_tool_budget}: {recovery_reason}"
                    ),
                    "The partial draft remains editable and can be sent through the automatic Generator/Runner recovery loop.",
                ],
                error=None,
                connected=mcp.connected,
                tool_names=mcp.tool_names,
                planner_recovery_used=True,
                confidence="partial",
            )
    steps = [*preflight.steps, *list(final_state.get("steps", []))]
    final_message = final_state["messages"][-1]
    plan_markdown = redact_sensitive_text(_message_text(final_message).strip())

    missing_existing_fields = _missing_planner_existing_value_fields(
        task,
        plan_markdown,
        preflight_snapshot=preflight.snapshot_text,
        final_state=final_state,
    )
    if missing_existing_fields and effective_explorer_enabled:
        field_list = "、".join(missing_existing_fields)
        steps.append(
            "Planner existing-value contract check found missing field/value/source/evidence; "
            "starting one focused live-data exploration retry."
        )
        data_retry_state = {
            "messages": [
                *final_state["messages"],
                HumanMessage(
                    content=(
                        "The draft cannot be handed to Generator yet. The user requires an existing business value "
                        f"for these fields: {field_list}. Continue from the browser's current live state, take a fresh "
                        "snapshot, inspect the relevant list/table/read-only detail, and record a real non-empty value "
                        "for each field using exactly: EXISTING_VALUE field=\"...\"; value=\"...\"; "
                        "source=\"...\"; evidence=\"...\". Do not use environment variables, empty values, "
                        "positions, or guesses. If the page has no usable record, return TEST_DATA_REQUIRED with the "
                        "field and observed blocker. Then return the complete Planner Markdown."
                    )
                ),
            ],
            "steps": [
                *list(final_state.get("steps", [])),
                "Planner focused existing-value exploration retry started.",
            ],
        }
        try:
            final_state = await graph.ainvoke(
                data_retry_state,
                {"recursion_limit": recursion_limit},
            )
            final_message = final_state["messages"][-1]
            plan_markdown = redact_sensitive_text(_message_text(final_message).strip())
            steps = [*preflight.steps, *list(final_state.get("steps", []))]
            missing_existing_fields = _missing_planner_existing_value_fields(
                task,
                plan_markdown,
                preflight_snapshot=preflight.snapshot_text,
                final_state=final_state,
            )
        except Exception as data_retry_exc:
            steps.append(
                "Planner focused existing-value exploration retry failed: "
                + _exception_leaf_text(data_retry_exc)
            )

    if missing_existing_fields:
        observation_text = _planner_tool_observation_text(preflight.snapshot_text, final_state)
        plan_markdown, derived_evidence = append_derived_existing_value_evidence(
            task.instruction,
            plan_markdown,
            observation_text,
        )
        if derived_evidence:
            steps.append(
                "Planner deterministically recovered existing-value provenance from the latest fresh table observation."
            )
            missing_existing_fields = _missing_planner_existing_value_fields(
                task,
                plan_markdown,
                preflight_snapshot=preflight.snapshot_text,
                final_state=final_state,
            )

    if missing_existing_fields or (
        requirement_existing_clauses(task.instruction)
        and "TEST_DATA_REQUIRED" in plan_markdown
    ):
        fields = "、".join(missing_existing_fields) or "用例指定字段"
        return PlannerRunResult(
            success=False,
            plan_markdown="",
            steps=[
                *steps,
                "Planner stopped before Generator because required existing-value evidence remained unavailable.",
            ],
            error=(
                f"TEST_DATA_REQUIRED: 字段“{fields}”要求输入页面中已存在的业务值，但 Planner "
                "没有取得可验证的非空值、页面来源和观察证据。请确认当前页面确有可用记录后重新运行。"
            ),
            connected=mcp.connected,
            tool_names=mcp.tool_names,
            planner_recovery_used=planner_recovery_used,
            confidence="partial",
        )

    return PlannerRunResult(
        success=bool(plan_markdown),
        plan_markdown=plan_markdown,
        steps=steps,
        error=None if plan_markdown else "Planner did not produce a test plan.",
        connected=mcp.connected,
        tool_names=mcp.tool_names,
        planner_recovery_used=planner_recovery_used,
        confidence="recovered" if planner_recovery_used else "normal",
    )
