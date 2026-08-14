"""Executor Agent for running a planned test through Playwright MCP."""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from .browser_preflight import run_browser_preflight
from .prompts import SYSTEM_PROMPT
from .safety import redact_sensitive_text, safe_json_dumps
from .schemas import ExecutionResult, TestPlan, TestTask


FAILURE_SUMMARY_PATTERNS = (
    r"\bfinal_status\s*:\s*fail\b",
    r"\bwhat failed\b",
    r"\bfailed\b",
    r"\bfailure\b",
    r"\bunsuccessful\b",
    r"\bnot successfully\b",
    r"\bwas not successful\b",
    r"\bdid not\s+(appear|complete|finish|add|create|submit|verify|succeed)\b",
    r"\bdidn't\s+(appear|complete|finish|add|create|submit|verify|succeed)\b",
    r"\bdoes not\s+(appear|exist|show|match|contain)\b",
    r"\bcould not\b",
    r"\bunable to\b",
    r"\bnot able to\b",
    r"\btimed out\b",
    r"\btimeout\b",
    r"\binvalid element\b",
    r"\bincorrect\b.*\bselector\b",
    r"\bnot appear\b",
    r"\bnot visible\b",
    r"\bnot added\b",
    r"\bnot completed\b",
    r"\berror\b",
    r"\bissue\b",
    "\u5931\u8d25",
    "\u672a\u80fd",
    "\u65e0\u6cd5",
    "\u4e0d\u80fd",
    "\u672a\u627e\u5230",
    "\u4e0d\u53ef\u89c1",
    "\u8d85\u65f6",
    "\u9519\u8bef",
    "\u6ca1\u6709.*\u6210\u529f",
)

NON_FAILURE_SUMMARY_PATTERNS = (
    r"\bno errors?\b",
    r"\bno failures?\b",
    r"\bno issues?\b",
    r"\bwithout errors?\b",
    r"\bwithout issues?\b",
    r"\bsuccessfully completed\b",
    "\u6ca1\u6709\u9519\u8bef",
    "\u65e0\u9519\u8bef",
    "\u6ca1\u6709\u5931\u8d25",
    "\u65e0\u5931\u8d25",
    "\u6210\u529f\u5b8c\u6210",
)

FAILED_TOOL_STEP_MARKERS = (
    " failed:",
    "not available",
    "tool blocked",
    "tool returned failure",
)

DEFAULT_EXECUTOR_TIMEOUT_SECONDS = 180


def _executor_timeout_seconds() -> int:
    raw_value = os.getenv("EXECUTOR_TIMEOUT_SECONDS", "").strip()
    if not raw_value:
        return DEFAULT_EXECUTOR_TIMEOUT_SECONDS

    try:
        timeout = int(raw_value)
    except ValueError:
        return DEFAULT_EXECUTOR_TIMEOUT_SECONDS

    return max(30, timeout)


def _summary_status(summary: str) -> str | None:
    lower_summary = summary.lower()
    if re.search(r"\bfinal_status\s*:\s*fail\b", lower_summary):
        return "fail"
    if re.search(r"\bfinal_status\s*:\s*pass\b", lower_summary):
        return "pass"
    return None


def _plan_as_text(plan: TestPlan) -> str:
    lines = [f"Goal: {plan.goal}"]
    if plan.preconditions:
        lines.append("Preconditions:")
        lines.extend(f"- {item}" for item in plan.preconditions)
    if plan.steps:
        lines.append("Plan steps:")
        for step in plan.steps:
            expected = f" Expected result: {step.expected_result}" if step.expected_result else ""
            lines.append(f"{step.id}. {step.action}{expected}")
    if plan.expected_result:
        lines.append(f"Overall expected result: {plan.expected_result}")
    return "\n".join(lines)


def _build_execution_message(task: TestTask, plan: TestPlan, *, preflight_snapshot: str = "") -> str:
    lines = []
    if task.initial_url:
        lines.append(f"Initial URL: {task.initial_url}")
    lines.append(f"User instruction: {task.instruction.strip()}")
    lines.append("")
    lines.append("Test plan:")
    lines.append(_plan_as_text(plan))
    if preflight_snapshot:
        lines.extend(
            [
                "",
                "Deterministic preflight snapshot from the current Executor browser session:",
                preflight_snapshot,
            ]
        )
    lines.append("")
    lines.append(
        "Use the available Playwright MCP tools to execute the test plan. "
        "A deterministic Executor preflight has already set a fixed viewport, loaded the initial URL, "
        "and waited for page stability. Do not navigate again unless the next snapshot shows the wrong "
        "page. Your first browser tool call in this execution loop must be browser_snapshot, then use "
        "that current Executor snapshot before interacting with page elements. "
        "Planner observations, labels, refs, or locator hints may come from a different browser "
        "session; treat them as test intent only, never as current element identity. "
        "Do not invent XPath selectors, CSS selectors, DOM paths, or element references. "
        "When a tool needs a ref, use the exact ref from the latest Executor browser_snapshot only. "
        "All browser_click, browser_fill_form, browser_type, browser_hover, browser_drag, and "
        "browser_select_option calls must include refs from the latest snapshot; natural-language "
        "targets without refs are blocked because they are unreliable on dynamic or iframe-heavy pages. "
        "Treat the tool's element/description field as human-readable text, not as a selector. "
        "If an element is missing or a ref is stale, take a new snapshot and recover when possible. "
        "For login pages, first inspect whether the username/password fields are already visible; "
        "if they are visible, fill them directly instead of clicking a generic login link first. "
        "If the login form is inside an iframe, modal, popup, or newly opened tab, use the latest "
        "snapshot plus browser_tabs when needed to identify and continue in the active context. "
        "If a click or fill tool returns without an error, do not later claim that the action could "
        "not be performed; inspect the next snapshot and report the actual observed state. "
        "If a tool result reports an error, timeout, missing element, stale ref, or locator failure, "
        "treat that specific tool action as failed and recover with a fresh snapshot when possible. "
        "If a tool call is blocked for selector-like target text, immediately take browser_snapshot "
        "and retry with accessible names or refs from the snapshot; do not repeat the selector. "
        "If a tool call is blocked because refs are missing, take browser_snapshot, inspect the refs in "
        "the returned accessibility tree, and retry the interaction with those exact refs. "
        "After any action that mutates the DOM, such as pressing Enter to add an item or clicking a "
        "checkbox, take a fresh snapshot before the next interaction. "
        "For repeated list rows, identify each row or checkbox from the current snapshot and interact "
        "with one concrete element at a time. "
        "For TodoMVC-style checkboxes, find checkbox/toggle elements in the snapshot near the todo "
        "text and click their refs one by one; never use XPath for them. "
        "If a direct checkbox ref is not visible, snapshot again and explain the observed accessible "
        "tree before failing. "
        "Before the final answer, take another browser_snapshot and compare the page state to the "
        "user-requested result. "
        "Accurately summarize which steps succeeded and which failed. "
        "Write the exact final line `FINAL_STATUS: PASS` only if all required user actions and "
        "validations succeeded. "
        "If any required action, assertion, wait, or verification failed, the final answer must "
        "include `FINAL_STATUS: FAIL` and `FAILURE_REASON:`. "
        "For credentialed login checks, mark PASS only when an authenticated page state is visible, "
        "such as mailbox content, account identity, or a clearly logged-in URL. "
        "If the site rejects credentials, shows a captcha/security challenge, or stays on the login "
        "form, report FAIL with the observed page message or state rather than a locator guess. "
        "A successful screenshot after a failed action does not make the test successful. "
        "If the final page state does not structurally or visibly match the user request, the run "
        "must be FAIL. "
        "The UI relies on FINAL_STATUS for classification; omitting FINAL_STATUS means the run is incomplete."
    )
    return "\n".join(lines)


def _summary_indicates_failure(summary: str) -> bool:
    status = _summary_status(summary)
    lower_summary = summary.lower()
    if status == "fail":
        return True
    if status == "pass":
        return False

    if any(re.search(pattern, lower_summary) for pattern in FAILURE_SUMMARY_PATTERNS):
        return not any(re.search(pattern, lower_summary) for pattern in NON_FAILURE_SUMMARY_PATTERNS)

    return False


def _failure_reason(summary: str, failed_tool_steps: list[str]) -> str | None:
    if failed_tool_steps:
        return "\n".join(failed_tool_steps)

    status = _summary_status(summary)
    if status == "pass":
        return None
    if status == "fail":
        return f"Final answer indicates failure: {summary}"

    if _summary_indicates_failure(summary):
        return f"Final answer indicates failure: {summary}"

    return (
        "Final answer did not include FINAL_STATUS: PASS or FINAL_STATUS: FAIL, "
        "so it cannot be trusted as a completed test."
    )


async def _capture_final_screenshot(mcp: Any) -> list[str]:
    tool_by_name = {str(getattr(tool, "name", "")): tool for tool in getattr(mcp, "tools", [])}
    for tool_name in ("browser_take_screenshot", "browser_screenshot"):
        tool = tool_by_name.get(tool_name)
        if tool is None:
            continue
        try:
            if hasattr(tool, "ainvoke"):
                result = await tool.ainvoke({})
            else:
                result = await asyncio.to_thread(tool.invoke, {})
        except Exception as exc:
            return [f"Final screenshot capture skipped: {type(exc).__name__}: {exc}"]
        return [f"Final screenshot captured with {tool_name}: {safe_json_dumps(result, max_length=3000)}"]
    return []


async def execute_test_plan(
    *,
    task: TestTask,
    plan: TestPlan,
    mcp: Any,
    provider_id: str,
    model_name: str,
) -> ExecutionResult:
    # Imported lazily to keep graph.py as the current compatibility boundary.
    from .graph import _build_graph, _message_text

    preflight = await run_browser_preflight(
        mcp=mcp,
        initial_url=task.initial_url,
        stage_name="Executor",
        capture_snapshot=False,
    )
    graph = _build_graph(mcp.tools, provider_id, model_name)
    initial_state = {
        "messages": [
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=_build_execution_message(task, plan, preflight_snapshot=preflight.snapshot_text)),
        ],
        "steps": [],
    }
    timeout_seconds = _executor_timeout_seconds()
    try:
        final_state = await asyncio.wait_for(
            graph.ainvoke(initial_state, {"recursion_limit": 50}),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        evidence_steps = await _capture_final_screenshot(mcp)
        timeout_message = (
            f"Executor timed out after {timeout_seconds} seconds before returning a final trusted result. "
            "The browser may already have completed or closed, but the Agent did not finish its final "
            "model/tool loop. Retry with a narrower plan, or increase EXECUTOR_TIMEOUT_SECONDS."
        )
        return ExecutionResult(
            success=False,
            summary=timeout_message,
            steps=[*preflight.steps, *evidence_steps, timeout_message],
            error=timeout_message,
            connected=mcp.connected,
            tool_names=mcp.tool_names,
        )

    evidence_steps = await _capture_final_screenshot(mcp)
    steps = [*preflight.steps, *list(final_state.get("steps", [])), *evidence_steps]
    final_message = final_state["messages"][-1]
    summary = _message_text(final_message).strip() or "Agent finished without returning a text summary."
    failed_tool_steps = [
        step
        for step in steps
        if any(marker in step.lower() for marker in FAILED_TOOL_STEP_MARKERS)
    ]
    error = _failure_reason(summary, failed_tool_steps)

    return ExecutionResult(
        success=error is None,
        summary=redact_sensitive_text(summary),
        steps=steps,
        error=redact_sensitive_text(error),
        connected=mcp.connected,
        tool_names=mcp.tool_names,
    )
