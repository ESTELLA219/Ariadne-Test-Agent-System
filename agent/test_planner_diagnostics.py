from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.messages import AIMessage

from agent.browser_preflight import BrowserPreflightResult
from agent.browser_preflight import _invoke_tool as invoke_preflight_tool
from agent.graph import (
    _blocked_missing_ref_tool_call,
    _blocked_planner_stale_action_tool_call,
    _blocked_selector_tool_call,
    _known_error_message,
)
from agent.planner import (
    _build_planner_raw_message,
    _fallback_planner_markdown,
    plan_from_site,
    recovery_plan_markdown_from_context,
)
from agent.planner_setup import _invoke_tool as invoke_setup_tool
from agent.schemas import PlannerRunResult, TestTask
from agent.service import _planner_failure_is_transient_mcp


class TimeoutTool:
    name = "browser_snapshot"

    async def ainvoke(self, args: dict[str, object]) -> object:
        raise asyncio.TimeoutError()


class _PlannerGraph:
    def __init__(self, result: dict[str, object] | BaseException) -> None:
        self.result = result

    async def ainvoke(self, state: dict[str, object], config: dict[str, object]) -> dict[str, object]:
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class PlannerDiagnosticsTests(unittest.TestCase):
    def test_preflight_timeout_names_tool_and_stage(self) -> None:
        with self.assertRaises(TimeoutError) as raised:
            asyncio.run(invoke_preflight_tool(TimeoutTool(), {}, stage_name="Planner"))

        message = str(raised.exception)
        self.assertIn("Planner preflight tool browser_snapshot timed out", message)
        self.assertIn("before LLM Explorer could run", message)

    def test_setup_timeout_names_tool_and_setup_boundary(self) -> None:
        with self.assertRaises(TimeoutError) as raised:
            asyncio.run(invoke_setup_tool(TimeoutTool(), {}))

        message = str(raised.exception)
        self.assertIn("Planner setup tool browser_snapshot timed out", message)
        self.assertIn("before Planner Explorer could observe", message)

    def test_known_planner_timeout_preserves_specific_tool_detail(self) -> None:
        detail = "Planner setup tool browser_snapshot timed out after 15s while replaying reusable setup DSL."

        message = _known_error_message(TimeoutError(detail), stage="planner")

        self.assertEqual(detail, message)

    def test_planner_mode_requires_snapshot_ref_for_actions(self) -> None:
        reason = _blocked_missing_ref_tool_call(
            "browser_click",
            {"element": "Information Service"},
            planner_mode=True,
        )

        self.assertIsNotNone(reason)
        self.assertIn("no snapshot ref", reason or "")

    def test_planner_accepts_playwright_mcp_target_snapshot_ref(self) -> None:
        args = {"element": "Phone login tab", "target": "[ref=e42]"}

        self.assertIsNone(_blocked_missing_ref_tool_call("browser_click", args, planner_mode=True))
        self.assertIsNone(_blocked_selector_tool_call("browser_click", args))

    def test_planner_blocks_chained_actions_after_state_change(self) -> None:
        reason = _blocked_planner_stale_action_tool_call(
            "browser_click",
            snapshot_required_after_action=True,
            last_state_changing_tool="browser_click",
        )

        self.assertIsNotNone(reason)
        self.assertIn("Take browser_snapshot first", reason or "")

    def test_unknown_empty_connection_failure_is_not_transient_mcp(self) -> None:
        result = PlannerRunResult(
            success=False,
            error="Missing langchain-mcp-adapters. Run pip install -r requirements.txt first.",
            connected=False,
            tool_names=[],
        )

        self.assertFalse(_planner_failure_is_transient_mcp(result))

    def test_planner_tool_timeout_remains_transient(self) -> None:
        result = PlannerRunResult(
            success=False,
            error="Planner tool browser_click timed out after 30s with args {}.",
            connected=True,
            tool_names=["browser_click"],
        )

        self.assertTrue(_planner_failure_is_transient_mcp(result))

    def test_planner_setup_timeout_is_not_recovered_as_live_explorer_timeout(self) -> None:
        result = PlannerRunResult(
            success=False,
            error=(
                "Planner setup tool browser_snapshot timed out after 15s while replaying reusable setup DSL. "
                "Verify the reusable route asset still reaches its checkpoint."
            ),
            connected=False,
            tool_names=[],
        )

        self.assertFalse(_planner_failure_is_transient_mcp(result))

    def test_fallback_plan_preserves_explicit_phone_sms_login(self) -> None:
        task = TestTask(
            instruction="\u624b\u673a\u53f7 13800000000 \u9a8c\u8bc1\u7801 123456 \u767b\u5f55",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        fallback = _fallback_planner_markdown(
            task=task,
            preflight_snapshot="login page",
            reason="loop guard",
            tool_budget=3,
        )
        recovery = recovery_plan_markdown_from_context(task=task)

        self.assertIn("phone/mobile", fallback)
        self.assertIn("smsCode", fallback)
        self.assertIn("do not replace them with TEST_USERNAME/TEST_PASSWORD", fallback)
        self.assertIn("do not replace explicit phone/SMS login values with TEST_USERNAME/TEST_PASSWORD", recovery)

    def test_planner_fallback_preserves_cross_round_recovery_evidence(self) -> None:
        task = TestTask(
            instruction="Create a record, capture its order number, and verify that same record.",
            initial_url="https://example.test/orders",
            llm_provider="openai",
            llm_model="test",
        )
        feedback = (
            "previous_failed_stage=generator\n"
            "active_page_url=https://example.test/orders/created\n"
            "required_contract_gaps=capture_order_number is required\n"
            "Do not repeat an equivalent plan or Action DSL."
        )

        fallback = _fallback_planner_markdown(
            task=task,
            preflight_snapshot="Order created; number A-42 is visible.",
            reason="planner timeout",
            tool_budget=3,
            recovery_feedback=feedback,
        )
        recovery = recovery_plan_markdown_from_context(task=task, recovery_feedback=feedback)

        for plan in (fallback, recovery):
            self.assertIn("capture_order_number", plan)
            self.assertIn("active_page_url=https://example.test/orders/created", plan)
            self.assertIn("Do not repeat an equivalent plan", plan)

    def test_runtime_auth_context_limits_account_password_envs(self) -> None:
        task = TestTask(
            instruction="\u624b\u673a\u53f7 13800000000 \u9a8c\u8bc1\u7801 123456 \u767b\u5f55",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        with patch.dict("os.environ", {"TEST_USERNAME": "admin", "TEST_PASSWORD": "secret"}, clear=False):
            message = _build_planner_raw_message(task)

        self.assertIn("TEST_USERNAME and TEST_PASSWORD are configured for account/password login only", message)
        self.assertIn("do not use them for phone/SMS login", message)

    def test_explorer_prompt_does_not_stop_at_phone_login_tab_or_intermediate_homepage(self) -> None:
        task = TestTask(
            instruction="使用手机号和验证码登录后进入乡村文旅票务页面并完成购票验证",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        message = _build_planner_raw_message(task)

        self.assertIn("do not stop after selecting the phone-login tab", message)
        self.assertIn("Do not finalize after an intermediate tab", message)
        self.assertIn("include every requested transition", message)

    def test_planner_timeout_retries_automatically_with_larger_budget(self) -> None:
        task = TestTask(
            instruction="Open the product and verify the final page.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        build_calls: list[dict[str, object]] = []

        def fake_build_graph(*args: object, **kwargs: object) -> _PlannerGraph:
            build_calls.append(dict(kwargs))
            if len(build_calls) == 1:
                return _PlannerGraph(TimeoutError("timed out"))
            return _PlannerGraph(
                {
                    "messages": [AIMessage(content="# Test Goal\nRecovered complete plan")],
                    "steps": ["Fresh browser snapshot captured during automatic recovery."],
                }
            )

        with (
            patch.dict("os.environ", {"PLANNER_MAX_TOOL_CALLS": ""}, clear=False),
            patch("agent.planner.run_browser_preflight", return_value=BrowserPreflightResult(snapshot_text="home")),
            patch("agent.graph._build_graph", side_effect=fake_build_graph),
        ):
            result = asyncio.run(
                plan_from_site(
                    task=task,
                    mcp=SimpleNamespace(tools=[], connected=True, tool_names=[]),
                    provider_id="openai",
                    model_name="test",
                )
            )

        self.assertTrue(result.success)
        self.assertTrue(result.planner_recovery_used)
        self.assertEqual("recovered", result.confidence)
        self.assertIn("Recovered complete plan", result.plan_markdown)
        self.assertEqual(32, build_calls[0]["max_tool_calls"])
        self.assertGreaterEqual(int(build_calls[1]["max_tool_calls"]), 40)

    def test_planner_repeated_timeout_persists_partial_draft_without_user_tuning_instruction(self) -> None:
        task = TestTask(
            instruction="Open the product and verify the final page.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )

        with (
            patch.dict("os.environ", {"PLANNER_MAX_TOOL_CALLS": ""}, clear=False),
            patch("agent.planner.run_browser_preflight", return_value=BrowserPreflightResult(snapshot_text="home")),
            patch(
                "agent.graph._build_graph",
                side_effect=[_PlannerGraph(TimeoutError("first timeout")), _PlannerGraph(TimeoutError("retry timeout"))],
            ),
        ):
            result = asyncio.run(
                plan_from_site(
                    task=task,
                    mcp=SimpleNamespace(tools=[], connected=True, tool_names=[]),
                    provider_id="openai",
                    model_name="test",
                )
            )

        self.assertTrue(result.success)
        self.assertTrue(result.plan_markdown.strip())
        self.assertEqual("partial", result.confidence)
        self.assertTrue(result.planner_recovery_used)
        step_text = "\n".join(result.steps)
        self.assertNotIn("PLANNER_MAX_TOOL_CALLS", step_text)
        self.assertNotIn("PLANNER_TOOL_TIMEOUT_SECONDS", step_text)


if __name__ == "__main__":
    unittest.main()
