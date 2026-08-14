from __future__ import annotations

import unittest

from agent.action_codegen import render_playwright_test
from agent.action_models import (
    ActionPlan,
    ClickText,
    ExpectPageOrPanelContains,
    Search,
    SearchAndSelect,
)
from agent.action_schema import normalize_runtime_action_plan
from agent.generator import _align_action_plan_with_planner_contract, _enforce_instruction_scope
from agent.healer import _targeted_repair_warnings
from agent.schemas import RunnerResult, TestTask
from agent.search_contract import recovery_behavior_fingerprint, search_result_selection_stalled
from agent.service import triage_runner_failure


SEARCH_SNAPSHOT = """
- textbox "输入关键字进行搜索" [ref=e1]: 乡村文旅
- generic [ref=e2]:
  - generic [ref=e3]: 乡村文旅
  - generic [ref=e4] [cursor=pointer]: 乡村文旅
"""


class SearchSelectionContractTests(unittest.TestCase):
    def test_runtime_normalizer_merges_search_then_same_name_result_click(self) -> None:
        plan = ActionPlan(
            steps=[
                Search(action="search", label="输入关键字进行搜索", value="乡村文旅"),
                ClickText(action="click_text", text="乡村文旅"),
            ]
        )
        normalized = normalize_runtime_action_plan(plan)
        self.assertEqual(1, len(normalized.steps))
        self.assertIsInstance(normalized.steps[0], SearchAndSelect)

        code = render_playwright_test(
            TestTask(
                instruction="搜索乡村文旅并点击搜索结果中的乡村文旅入口。",
                initial_url="https://example.test",
                llm_provider="fake",
                llm_model="fake",
            ),
            normalized,
        )
        self.assertIn("searchAndSelectResult", code)
        self.assertIn('resultText: "乡村文旅"', code)

    def test_generator_alignment_merges_search_and_removes_unrequested_detail_assertion(self) -> None:
        raw = ActionPlan(
            steps=[
                Search(action="search", label="输入关键字进行搜索", value="乡村文旅"),
                ClickText(action="click_text", text="乡村文旅"),
                ExpectPageOrPanelContains(
                    action="expect_page_or_panel_contains",
                    texts=["详情", "查看详情", "订单详情", "订单信息"],
                ),
            ]
        )
        approved = "- search 输入关键字进行搜索 for 乡村文旅\n- click_text 乡村文旅"
        aligned = _align_action_plan_with_planner_contract(approved, raw)
        scoped = _enforce_instruction_scope(
            TestTask(
                instruction="搜索乡村文旅，然后点击搜索结果中的乡村文旅入口。",
                initial_url="https://example.test",
                llm_provider="fake",
                llm_model="fake",
            ),
            aligned,
        )
        self.assertEqual(["search_and_select"], [step.action for step in scoped.steps])
        self.assertIn("removed generic detail", "\n".join(scoped.notes))

    def test_runner_snapshot_is_classified_before_auth_or_detail_noise(self) -> None:
        runner = RunnerResult(
            success=False,
            summary="Expected page or panel to contain order details",
            error="assertion failed",
            error_context_texts=[SEARCH_SNAPSHOT],
        )
        failure_context = f"Runner failed\n{SEARCH_SNAPSHOT}"
        triage = triage_runner_failure(
            runner,
            generated_code="await searchByLabel(page, { label: 'search', value: '乡村文旅' });",
            action_dsl='{"steps":[{"action":"search","label":"search","value":"乡村文旅"}]}',
            approved_plan="search then click 乡村文旅",
            failure_context=failure_context,
        )
        self.assertTrue(search_result_selection_stalled(failure_context))
        self.assertEqual("search_result_selection_gap", triage.category)
        self.assertTrue(triage.should_rerun_generator)
        self.assertFalse(triage.should_rerun_planner)

    def test_behavior_fingerprint_ignores_assertion_only_changes(self) -> None:
        base = """
        await searchByLabel(page, { label: 'search', value: '乡村文旅' });
        await expectPageOrPanelContains(page, ['详情']);
        """
        assertion_only = """
        await searchByLabel(page, { label: 'search', value: '乡村文旅' });
        await expectPageOrPanelContains(page, ['订单详情'], { timeout: 60000 });
        """
        interaction_fix = """
        page = await searchAndSelectResult(page, { label: 'search', value: '乡村文旅', resultText: '乡村文旅' });
        """
        self.assertEqual(recovery_behavior_fingerprint(base), recovery_behavior_fingerprint(assertion_only))
        self.assertNotEqual(recovery_behavior_fingerprint(base), recovery_behavior_fingerprint(interaction_fix))

    def test_healer_rejects_assertion_only_search_repair(self) -> None:
        warnings = _targeted_repair_warnings(
            "await searchByLabel(page, { label: 'search', value: '乡村文旅' });",
            SEARCH_SNAPSHOT,
        )
        self.assertTrue(any("searchAndSelectResult" in warning for warning in warnings))
        fixed = _targeted_repair_warnings(
            "page = await searchAndSelectResult(page, { label: 'search', value: '乡村文旅', resultText: '乡村文旅' });",
            SEARCH_SNAPSHOT,
        )
        self.assertFalse(any("searchAndSelectResult" in warning for warning in fixed))


if __name__ == "__main__":
    unittest.main()