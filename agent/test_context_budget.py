from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from agent import service_store
from agent.action_schema import parse_action_plan_json
from agent.context_budget import compact_plan_for_generator, estimate_text_tokens
from agent.generator import _build_generator_message, _normalize_explorer_only_model_actions
from agent.graph import _compact_graph_messages
from agent.healer import _build_healer_message
from agent.schemas import TestTask
from agent.service import AgentService, _context_budget_artifact_refs
from agent.service_schemas import JobState


class ContextBudgetTests(unittest.TestCase):
    def test_compact_plan_for_generator_omits_page_observations(self) -> None:
        plan = "\n\n".join(
            [
                "## Test Goal\nVerify checkout.",
                "## Page Observations\n" + ("FULL_OBSERVATION_TEXT " * 500),
                "## Generator-Compatible Action Outline\n- click_text Checkout\n- expect_text_visible Done",
                "## Assertions\n- Done is visible.",
                "## Evidence to Collect\n" + ("EVIDENCE_DETAIL " * 200),
                "## Automation Capability Gaps\n- none",
            ]
        )

        compacted = compact_plan_for_generator(plan)

        self.assertIn("click_text Checkout", compacted)
        self.assertIn("expect_text_visible Done", compacted)
        self.assertNotIn("FULL_OBSERVATION_TEXT", compacted)
        self.assertNotIn("EVIDENCE_DETAIL", compacted)

    def test_generator_prompt_uses_action_outline_not_full_observations(self) -> None:
        task = TestTask(
            instruction="Verify checkout.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        plan = "\n\n".join(
            [
                "## Page Observations\n" + ("FULL_PAGE_OBSERVATION " * 600),
                "## Generator-Compatible Action Outline\n- click_text Checkout\n- expect_text_visible Done",
                "## Assertions\n- Done is visible.",
            ]
        )

        prompt = _build_generator_message(task, plan, setup_context="Full setup DSL should not be repeated.")

        self.assertIn("click_text Checkout", prompt)
        self.assertIn("expect_text_visible Done", prompt)
        self.assertNotIn("FULL_PAGE_OBSERVATION", prompt)
        self.assertIn("The system will prepend verified setup Action DSL deterministically", prompt)

    def test_generator_contract_removes_planner_browser_tool_vocabulary(self) -> None:
        plan = """## Generator-Compatible Action Outline
- browser_navigate https://example.test
- browser_snapshot after load
- expect_page_interactive
"""

        compacted = compact_plan_for_generator(plan)

        self.assertNotIn("browser_navigate", compacted)
        self.assertNotIn("browser_snapshot", compacted)
        self.assertIn("expect_page_interactive", compacted)

    def test_generator_normalizes_redundant_initial_navigation_without_retry(self) -> None:
        raw = json.dumps(
            {
                "steps": [
                    {"action": "browser_navigate", "url": "https://example.test/"},
                    {"action": "browser_snapshot"},
                    {"action": "expect_page_interactive"},
                ]
            }
        )

        normalized, removed = _normalize_explorer_only_model_actions(
            raw,
            initial_url="https://example.test",
        )
        plan = parse_action_plan_json(normalized)

        self.assertEqual(["browser_navigate", "browser_snapshot"], removed)
        self.assertEqual(["expect_page_interactive"], [step.action for step in plan.steps])

    def test_generator_does_not_silently_remove_different_navigation(self) -> None:
        raw = json.dumps(
            {
                "steps": [
                    {"action": "browser_navigate", "url": "https://example.test/admin"},
                    {"action": "expect_page_interactive"},
                ]
            }
        )

        normalized, removed = _normalize_explorer_only_model_actions(
            raw,
            initial_url="https://example.test",
        )

        self.assertEqual([], removed)
        self.assertEqual(raw, normalized)

    def test_healer_prompt_compacts_long_failure_and_code(self) -> None:
        task = TestTask(
            instruction="Verify detail panel.",
            initial_url="https://example.test",
            llm_provider="openai",
            llm_model="test",
        )
        code = "\n".join(
            [
                "import { test, expect } from '@playwright/test';",
                "import { clickTextAndMaybeSwitchPage } from '../helpers';",
                *[f"const unused{i} = '{'CODE_NOISE ' * 50}';" for i in range(900)],
                "await expect(activePage.getByText('target detail')).toBeVisible();",
            ]
        )
        failure_context = (
            ("NOISE_LINE\n" * 20000)
            + "Error: locator timed out while waiting for target detail\n"
            + "Trace: runs/job/test/trace.zip\n"
        )

        prompt = _build_healer_message(
            task=task,
            approved_plan="## Generator-Compatible Action Outline\n- expect_text_visible target detail",
            action_dsl='{"steps":[{"action":"expect_text_visible","text":"target detail"}]}',
            generated_code=code,
            failure_context=failure_context,
        )

        self.assertIn("locator timed out", prompt)
        self.assertIn("target detail", prompt)
        self.assertLess(prompt.count("NOISE_LINE"), 20)
        self.assertLess(estimate_text_tokens(prompt), 90_000)

    def test_langgraph_history_is_compacted_before_model_call(self) -> None:
        old_target = os.environ.get("PLANNER_CONTEXT_TARGET_TOKENS")
        os.environ["PLANNER_CONTEXT_TARGET_TOKENS"] = "8000"
        try:
            messages = [
                SystemMessage(content="system rules"),
                HumanMessage(content="original goal"),
            ]
            for index in range(35):
                messages.append(
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "browser_snapshot",
                                "args": {"index": index},
                                "id": f"call-{index}",
                            }
                        ],
                    )
                )
                messages.append(
                    ToolMessage(
                        content=f"snapshot {index} " + ("OLD_TOOL_RESULT " * 1200),
                        tool_call_id=f"call-{index}",
                        name="browser_snapshot",
                    )
                )

            compacted, notes = _compact_graph_messages(
                messages,
                steps=[f"step {index}" for index in range(35)],
                final_answer_instruction="Return a plan.",
            )
        finally:
            if old_target is None:
                os.environ.pop("PLANNER_CONTEXT_TARGET_TOKENS", None)
            else:
                os.environ["PLANNER_CONTEXT_TARGET_TOKENS"] = old_target

        self.assertTrue(notes)
        self.assertLess(len(compacted), len(messages))
        self.assertIsInstance(compacted[0], SystemMessage)
        self.assertIsInstance(comped_goal := compacted[1], HumanMessage)
        self.assertIn("original goal", str(comped_goal.content))
        self.assertIn("Conversation history was compacted", str(compacted[2].content))

    def test_full_agent_job_status_defaults_to_compact_result(self) -> None:
        old_agent_state_dir = service_store.AGENT_STATE_DIR
        old_case_state_dir = service_store.CASE_STATE_DIR
        old_job_state_dir = service_store.JOB_STATE_DIR
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            service_store.AGENT_STATE_DIR = root
            service_store.CASE_STATE_DIR = root / "cases"
            service_store.JOB_STATE_DIR = root / "jobs"
            try:
                action_dsl = '{"steps":[{"action":"click_text","text":"A"}]}'
                service_store.save_job_state(
                    JobState(
                        job_id="job_context_budget",
                        kind="full_agent",
                        status="completed",
                        result={
                            "case_id": "case1",
                            "success": True,
                            "pipeline_action_dsl": action_dsl,
                            "pipeline_generated_code": "CODE\n" * 5000,
                            "pipeline_failure_context": "FAILURE\n" * 5000,
                            "items": [
                                {
                                    "item_id": "item1",
                                    "final_success": True,
                                    "plan_markdown": "PLAN\n" * 5000,
                                    "pipeline_segment_action_dsl": action_dsl,
                                    "cumulative_action_dsl": action_dsl,
                                    "generated_code": "ITEM_CODE\n" * 5000,
                                }
                            ],
                        },
                    )
                )
                service = AgentService(max_workers=1)
                compact = service.get_job_status("job_context_budget")
                full = service.get_job_status("job_context_budget", include_large_artifacts=True)
            finally:
                service_store.AGENT_STATE_DIR = old_agent_state_dir
                service_store.CASE_STATE_DIR = old_case_state_dir
                service_store.JOB_STATE_DIR = old_job_state_dir

        self.assertNotIn("pipeline_action_dsl", compact.result)
        self.assertNotIn("pipeline_generated_code", compact.result)
        self.assertNotIn("pipeline_failure_context", compact.result)
        self.assertTrue(compact.result["pipeline_action_dsl_available"])
        self.assertIn("pipeline_action_dsl", full.result)
        self.assertNotIn("generated_code", compact.result["items"][0])
        self.assertTrue(compact.result["items"][0]["generated_code_available"])

    def test_context_budget_status_exposes_compaction_telemetry(self) -> None:
        old_agent_state_dir = service_store.AGENT_STATE_DIR
        old_case_state_dir = service_store.CASE_STATE_DIR
        old_job_state_dir = service_store.JOB_STATE_DIR

        class FakeResult:
            steps = [
                "Planner initial prompt context budget compacted: ~80500 tokens (target 80000, hard 180000).",
                (
                    "Planner conversation history compacted before model call: "
                    "~190000 -> ~45000 tokens; omitted 24 earlier messages, kept 8 recent messages."
                ),
            ]

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            service_store.AGENT_STATE_DIR = root
            service_store.CASE_STATE_DIR = root / "cases"
            service_store.JOB_STATE_DIR = root / "jobs"
            try:
                service_store.save_job_state(
                    JobState(job_id="job_context_telemetry", kind="planner", status="running")
                )
                service = AgentService(max_workers=1)
                service._update_job(
                    "job_context_telemetry",
                    stage="planner",
                    message="Planner finished.",
                    artifact_refs=_context_budget_artifact_refs(
                        "planner",
                        FakeResult(),
                        case_id="case_context",
                        suite_item_id="route_login",
                    ),
                )
                status = service.get_context_budget_status("job_context_telemetry")
            finally:
                service_store.AGENT_STATE_DIR = old_agent_state_dir
                service_store.CASE_STATE_DIR = old_case_state_dir
                service_store.JOB_STATE_DIR = old_job_state_dir

        budget = status["context_budget"]
        self.assertTrue(budget["has_compaction"])
        self.assertEqual(2, budget["compacted_count"])
        self.assertEqual("tool_history", budget["latest"]["source"])
        self.assertEqual("case_context", budget["latest"]["case_id"])
        self.assertEqual("route_login", budget["latest"]["suite_item_id"])


if __name__ == "__main__":
    unittest.main()
