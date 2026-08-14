from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage

from agent.graph import _build_graph, _evaluate_dynamic_target_reached
from agent.planner import _dynamic_target_from_task
from agent.schemas import TestTask


class _ScriptedModel:
    def __init__(self, responses: list[AIMessage]) -> None:
        self.responses = list(responses)

    def bind_tools(self, tools: list[object]) -> "_ScriptedModel":
        return self

    async def ainvoke(self, messages: list[object]) -> AIMessage:
        return self.responses.pop(0)


class _SnapshotTool:
    name = "browser_snapshot"

    def __init__(self, snapshot: str) -> None:
        self.snapshot = snapshot
        self.calls = 0

    async def ainvoke(self, args: dict[str, object]) -> str:
        self.calls += 1
        return self.snapshot


def _task(instruction: str) -> TestTask:
    return TestTask(
        instruction=instruction,
        initial_url="https://unseen.example.test/start",
        llm_provider="openai",
        llm_model="test",
    )


class DynamicTargetReachedTests(unittest.TestCase):
    def test_target_uses_only_final_structured_expected_result(self) -> None:
        target = _dynamic_target_from_task(
            _task(
                "## Steps and Expected\n"
                "1. Step: Open “Review Queue”.\n"
                "   Expected: “Review Queue” is visible.\n"
                "2. Step: Open “Final Workspace”.\n"
                "   Expected: “Final Workspace” and “Release Summary” are visible."
            )
        )

        self.assertEqual(("Final Workspace", "Release Summary"), target["text_signals"])
        self.assertNotIn("Review Queue", target["text_signals"])
        self.assertEqual("final structured expected result", target["source"])

    def test_negative_expected_literal_is_never_a_reached_signal(self) -> None:
        target = _dynamic_target_from_task(
            _task(
                "## Steps and Expected\n"
                "1. Step: Open “Final Workspace”.\n"
                "   Expected: The page remains at “Final Workspace” and does not show “Fatal Error”."
            )
        )

        self.assertEqual(("Final Workspace",), target["text_signals"])
        self.assertNotIn("Fatal Error", target["text_signals"])

    def test_final_step_is_fallback_when_expected_has_no_literal_target(self) -> None:
        target = _dynamic_target_from_task(
            _task(
                "## Steps and Expected\n"
                "1. Step: Open Review Queue.\n"
                "   Expected: The intermediate view loads.\n"
                "2. Step: Open Inventory Observatory.\n"
                "   Expected: The requested destination loads successfully."
            )
        )

        self.assertEqual(("Inventory Observatory",), target["text_signals"])
        self.assertEqual("final structured step", target["source"])

    def test_runtime_wrapper_and_initial_url_do_not_become_target(self) -> None:
        target = _dynamic_target_from_task(
            _task(
                "Platform runtime authentication contract:\n"
                "Initial URL: https://unseen.example.test/start\n"
                "End platform runtime authentication contract.\n\n"
                "Current route/case instruction:\n\n"
                "Open “Inventory Observatory”."
            )
        )

        self.assertEqual(("Inventory Observatory",), target["text_signals"])
        self.assertEqual((), target["url_signals"])

    def test_generic_unquoted_transition_target_is_request_derived(self) -> None:
        target = _dynamic_target_from_task(_task("Sign in and enter Inventory Observatory"))

        self.assertEqual(("Inventory Observatory",), target["text_signals"])

    def test_navigation_or_menu_only_text_never_reaches_target(self) -> None:
        target = {"text_signals": ("Inventory Observatory",), "source": "test"}
        snapshot = """### Page
- Page URL: https://unseen.example.test/start
- Page Title: Unseen Suite
### Snapshot
- navigation "Primary":
  - menuitem "Inventory Observatory" [ref=e10]
  - link "Inventory Observatory" [ref=e11]
"""

        evaluation = _evaluate_dynamic_target_reached(target, snapshot)

        self.assertFalse(evaluation.reached)
        self.assertEqual((), evaluation.matched_text_signals)

    def test_specific_heading_is_a_high_precision_match(self) -> None:
        target = {"text_signals": ("Inventory Observatory",), "source": "test"}
        snapshot = """### Page
- Page URL: https://unseen.example.test/inventory
- Page Title: Unseen Suite
### Snapshot
- heading "Inventory Observatory" [level=1] [ref=e21]
"""

        evaluation = _evaluate_dynamic_target_reached(target, snapshot)

        self.assertTrue(evaluation.reached)
        self.assertEqual(("Inventory Observatory",), evaluation.matched_text_signals)

    def test_page_title_alone_is_not_enough_for_single_target(self) -> None:
        target = {"text_signals": ("Inventory Observatory",), "source": "test"}
        snapshot = """### Page
- Page URL: https://unseen.example.test/sign-in
- Page Title: Inventory Observatory - Sign in
### Snapshot
- textbox "Account" [ref=e25]
- textbox "Password" [ref=e26]
- button "Continue" [ref=e27]
"""

        evaluation = _evaluate_dynamic_target_reached(target, snapshot)

        self.assertFalse(evaluation.reached)
        self.assertEqual(("Inventory Observatory",), evaluation.matched_text_signals)

    def test_explicit_expected_url_can_confirm_target_without_business_keywords(self) -> None:
        target = _dynamic_target_from_task(
            _task(
                "## Steps and Expected\n"
                "1. Step: Complete the requested transition.\n"
                "   Expected: URL is https://unseen.example.test/app/records"
            )
        )
        snapshot = """### Page
- Page URL: https://unseen.example.test/app/records
- Page Title: Unseen Suite
### Snapshot
- navigation "Primary":
  - menuitem "Records" [ref=e28]
"""

        evaluation = _evaluate_dynamic_target_reached(target, snapshot)

        self.assertTrue(evaluation.reached)
        self.assertEqual(("https://unseen.example.test/app/records",), evaluation.matched_url_signals)
        self.assertEqual((), evaluation.matched_text_signals)

    def test_explicit_expected_url_does_not_prefix_match_a_different_route(self) -> None:
        target = {
            "text_signals": (),
            "url_signals": ("https://unseen.example.test/app/records",),
            "source": "test",
        }
        snapshot = """### Page
- Page URL: https://unseen.example.test/app/records-archive
- Page Title: Unseen Suite
### Snapshot
- heading "Archive" [level=1] [ref=e29]
"""

        self.assertFalse(_evaluate_dynamic_target_reached(target, snapshot).reached)

    def test_short_or_tabular_only_signal_does_not_false_positive(self) -> None:
        target = {"text_signals": ("Items",), "source": "test"}
        snapshot = """### Page
- Page URL: https://unseen.example.test/list
- Page Title: Unseen Suite
### Snapshot
- columnheader "Items" [ref=e31]
"""

        self.assertFalse(_evaluate_dynamic_target_reached(target, snapshot).reached)

    def test_multiple_signals_need_primary_semantic_evidence(self) -> None:
        target = {
            "text_signals": ("Inventory Observatory", "Release Summary"),
            "source": "test",
        }
        snapshot = """### Page
- Page URL: https://unseen.example.test/inventory
- Page Title: Unseen Suite
### Snapshot
- heading "Inventory Observatory" [level=1] [ref=e41]
- columnheader "Release Summary" [ref=e42]
"""

        evaluation = _evaluate_dynamic_target_reached(target, snapshot)

        self.assertTrue(evaluation.reached)
        self.assertEqual(2, len(evaluation.matched_text_signals))

    def test_one_of_multiple_expected_signals_does_not_stop_early(self) -> None:
        target = {
            "text_signals": ("Inventory Observatory", "Release Summary"),
            "source": "test",
        }
        snapshot = """### Page
- Page URL: https://unseen.example.test/inventory
- Page Title: Unseen Suite
### Snapshot
- heading "Inventory Observatory" [level=1] [ref=e45]
"""

        self.assertFalse(_evaluate_dynamic_target_reached(target, snapshot).reached)

    def test_multiple_requirement_controls_can_confirm_target_without_page_keywords(self) -> None:
        target = {
            "text_signals": ("Lifecycle State", "Search", "Clear"),
            "source": "test",
        }
        snapshot = """### Page
- Page URL: https://unseen.example.test/records
- Page Title: Unseen Suite
### Snapshot
- combobox "Lifecycle State" [ref=e46]
- button "Search" [ref=e47]
- button "Clear" [ref=e48]
"""

        evaluation = _evaluate_dynamic_target_reached(target, snapshot)

        self.assertTrue(evaluation.reached)
        self.assertEqual(3, len(evaluation.matched_text_signals))

    def test_shadow_mode_records_match_without_forcing_stop(self) -> None:
        snapshot = """### Page
- Page URL: https://unseen.example.test/inventory
- Page Title: Unseen Suite
### Snapshot
- heading "Inventory Observatory" [level=1] [ref=e51]
"""
        tool = _SnapshotTool(snapshot)
        model = _ScriptedModel(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "browser_snapshot", "args": {}, "id": "snapshot-1"}],
                ),
                AIMessage(content="final planner markdown"),
            ]
        )

        with patch("agent.graph._create_model", return_value=model):
            graph = _build_graph(
                [tool],
                final_answer_instruction="Produce the final plan.",
                dynamic_target={"text_signals": ("Inventory Observatory",), "source": "test"},
                target_reached_mode="shadow",
            )
            result = asyncio.run(
                graph.ainvoke(
                    {"messages": [HumanMessage(content="plan")], "steps": []},
                    {"recursion_limit": 8},
                )
            )

        self.assertEqual(1, tool.calls)
        self.assertTrue(any("TargetReached shadow match" in step for step in result["steps"]))
        self.assertFalse(any("Agent stopped tool loop" in step for step in result["steps"]))

    def test_hard_mode_uses_existing_forced_stop_after_fresh_snapshot(self) -> None:
        snapshot = """### Page
- Page URL: https://unseen.example.test/inventory
- Page Title: Unseen Suite
### Snapshot
- heading "Inventory Observatory" [level=1] [ref=e61]
"""
        tool = _SnapshotTool(snapshot)
        model = _ScriptedModel(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "browser_snapshot", "args": {}, "id": "snapshot-1"}],
                ),
                AIMessage(content="forced final planner markdown"),
            ]
        )

        with patch("agent.graph._create_model", return_value=model):
            graph = _build_graph(
                [tool],
                final_answer_instruction="Produce the final plan.",
                dynamic_target={"text_signals": ("Inventory Observatory",), "source": "test"},
                target_reached_mode="hard",
            )
            result = asyncio.run(
                graph.ainvoke(
                    {"messages": [HumanMessage(content="plan")], "steps": []},
                    {"recursion_limit": 8},
                )
            )

        self.assertEqual(1, tool.calls)
        self.assertTrue(any("TargetReached hard match" in step for step in result["steps"]))
        self.assertTrue(any("Agent stopped tool loop" in step for step in result["steps"]))
        self.assertEqual("forced final planner markdown", result["messages"][-1].content)

    def test_hard_mode_can_stop_before_first_explorer_call_from_preflight(self) -> None:
        snapshot = """### Page
- Page URL: https://unseen.example.test/inventory
- Page Title: Unseen Suite
### Snapshot
- heading "Inventory Observatory" [level=1] [ref=e71]
"""
        model = _ScriptedModel([AIMessage(content="preflight final planner markdown")])

        with patch("agent.graph._create_model", return_value=model):
            graph = _build_graph(
                [],
                final_answer_instruction="Produce the final plan.",
                dynamic_target={"text_signals": ("Inventory Observatory",), "source": "test"},
                initial_snapshot=snapshot,
                target_reached_mode="hard",
            )
            result = asyncio.run(
                graph.ainvoke(
                    {"messages": [HumanMessage(content="plan")], "steps": []},
                    {"recursion_limit": 4},
                )
            )

        self.assertTrue(any("TargetReached hard match" in step for step in result["steps"]))
        self.assertTrue(any("Agent stopped tool loop" in step for step in result["steps"]))


if __name__ == "__main__":
    unittest.main()
