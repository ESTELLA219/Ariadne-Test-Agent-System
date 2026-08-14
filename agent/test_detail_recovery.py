import unittest

from agent.action_codegen import render_playwright_test
from agent.action_schema import parse_action_plan_json
from agent.detail_contract import (
    code_uses_modal_only_detail_oracle,
    detail_presentation_evidence,
    extract_detail_assertion_evidence,
    normalize_detail_presentation_actions,
)
from agent.failure_triage import triage_runner_failure
from agent.healer import _deterministic_healer_fallback, _validate_healer_code
from agent.platform_source import to_platform_playwright_source
from agent.schemas import RunnerResult, TestTask
from agent.service import _generator_recovery_plan, _recovery_semantic_failure_key


DETAIL_FAILURE_CONTEXT = r'''
Error: expected a detail modal or drawer after clicking View details
expect(locator).toBeVisible() failed
Locator: locator('.ant-modal:visible, .ant-drawer:visible, .el-dialog:visible, [role="dialog"]:visible')
at expectDetailsWindowOpen (generated.spec.ts:56:48)

```yaml
- navigation "Breadcrumb"
- button "Details"
- tab "Application content" [selected]
- tabpanel "Application content":
  - text: "Activity type:"
  - textbox "Activity type:" [disabled]
  - text: "Application time:"
  - textbox "Application time:" [disabled]
  - text: "Contact phone:"
  - textbox "Contact phone:" [disabled]
```
'''


DETAIL_ASSERTION_FAILURE_CONTEXT = (
    "current_url: `https://example.test/#/change-habits/interview/detail?id=10`\n"
    "page_title: `\u79fb\u98ce\u6613\u4fd7\u957f\u4e50 - \u8be6\u60c5`\n"
    "Error: Expected page, dialog, drawer, or content panel to contain: "
    "\u67e5\u770b\u8be6\u60c5, \u8be6\u60c5, \u73b0\u573a\u5de1\u67e5\n"
    "### activePage Snapshot\n"
    "- tabpanel \"Application content\":\n"
    "  - text: \"\u73b0\u573a\u5de1\u67e5\"\n"
)


class DetailRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.task = TestTask(
            instruction="Open the first row details, verify the detail view, and return to the list.",
            initial_url="https://example.test/list",
            llm_provider="openai",
            llm_model="test",
        )

    def test_detail_snapshot_is_classified_as_presentation_mismatch(self) -> None:
        evidence = detail_presentation_evidence(DETAIL_FAILURE_CONTEXT)
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="View details reached content but modal assertion failed",
                error_context_texts=[DETAIL_FAILURE_CONTEXT],
            ),
            failure_context=DETAIL_FAILURE_CONTEXT,
        )

        self.assertTrue(evidence.mismatch)
        self.assertEqual("detail_presentation_mismatch", triage.category)
        self.assertEqual("generator", triage.recommended_owner)
        self.assertTrue(triage.should_rerun_generator)
        self.assertFalse(triage.should_rerun_planner)
        self.assertFalse(triage.healer_allowed)

    def test_view_control_text_is_not_detail_content_and_observed_route_is_added(self) -> None:
        evidence = extract_detail_assertion_evidence(DETAIL_ASSERTION_FAILURE_CONTEXT)
        self.assertEqual("\u79fb\u98ce\u6613\u4fd7\u957f\u4e50 - \u8be6\u60c5", evidence.title)
        self.assertEqual(("\u73b0\u573a\u5de1\u67e5",), evidence.body_texts)
        self.assertEqual("#/change-habits/interview/detail", evidence.url_marker)

        plan = parse_action_plan_json(
            '{"steps":['
            '{"action":"click_table_row_action","row":1,"actionText":"\\u67e5\\u770b\\u8be6\\u60c5",'
            '"postconditionTexts":["\\u67e5\\u770b\\u8be6\\u60c5","\\u8be6\\u60c5","\\u73b0\\u573a\\u5de1\\u67e5"]},'
            '{"action":"expect_page_or_panel_contains","texts":["\\u67e5\\u770b\\u8be6\\u60c5","\\u8be6\\u60c5","\\u73b0\\u573a\\u5de1\\u67e5"]},'
            '{"action":"close_modal","title":"\\u67e5\\u770b\\u8be6\\u60c5"},'
            '{"action":"expect_modal_closed","title":"\\u67e5\\u770b\\u8be6\\u60c5"}'
            ']}'
        )

        normalized, changed = normalize_detail_presentation_actions(
            plan,
            evidence_context=DETAIL_ASSERTION_FAILURE_CONTEXT,
            force_shape_agnostic=True,
        )

        self.assertTrue(changed)
        self.assertEqual(
            [
                "click_table_row_action",
                "expect_page_or_panel_contains",
                "expect_url_contains",
                "return_from_detail",
            ],
            [step.action for step in normalized.steps],
        )
        detail_assertion = normalized.steps[1]
        self.assertEqual(["\u73b0\u573a\u5de1\u67e5"], detail_assertion.texts)
        self.assertNotIn("\u67e5\u770b\u8be6\u60c5", detail_assertion.texts)
        self.assertNotIn("\u8be6\u60c5", detail_assertion.texts)
        self.assertEqual("#/change-habits/interview/detail", normalized.steps[2].text)
        self.assertEqual("\u79fb\u98ce\u6613\u4fd7\u957f\u4e50 - \u8be6\u60c5", normalized.steps[3].title)
        self.assertEqual(["\u73b0\u573a\u5de1\u67e5"], normalized.steps[0].postcondition_texts)

        code = render_playwright_test(self.task, normalized)
        self.assertIn("expectPageOrPanelContains", code)
        self.assertIn("toHaveURL", code)
        self.assertIn("change\\\\-habits/interview/detail", code)
        self.assertNotIn(
            '["\u67e5\u770b\u8be6\u60c5", "\u8be6\u60c5", "\u73b0\u573a\u5de1\u67e5"]',
            code,
        )

    def test_observed_detail_title_relaxes_optional_field_assertions(self) -> None:
        context = (
            "current_url: `https://example.test/#/feedback/list`\n"
            "page_title: `数字乡村平台 - 投诉建议`\n"
            "### activePage Snapshot\n"
            "- dialog \"处理建议\":\n"
            "  - heading \"处理建议\" [level=2]\n"
            "  - text: 处理反馈内容\n"
        )
        evidence = extract_detail_assertion_evidence(context)
        self.assertIn("处理建议", evidence.body_texts)

        plan = parse_action_plan_json(
            '{"steps":['
            '{"action":"click_table_row_action","row":1,"actionText":"查看"},'
            '{"action":"expect_page_or_panel_contains","texts":["建议id:","用户名称:","不存在的可选字段"]}'
            ']}'
        )
        normalized, changed = normalize_detail_presentation_actions(
            plan,
            evidence_context=context,
            force_shape_agnostic=True,
        )

        self.assertTrue(changed)
        self.assertEqual(["处理建议"], normalized.steps[1].texts)

    def test_detail_shape_mismatch_includes_shape_agnostic_control_text_failures(self) -> None:
        evidence = detail_presentation_evidence(DETAIL_ASSERTION_FAILURE_CONTEXT)
        self.assertTrue(evidence.mismatch)
        triage = triage_runner_failure(
            RunnerResult(
                success=False,
                summary="detail content assertion included the view control label",
                error_context_texts=[DETAIL_ASSERTION_FAILURE_CONTEXT],
            ),
            failure_context=DETAIL_ASSERTION_FAILURE_CONTEXT,
        )
        self.assertEqual("detail_presentation_mismatch", triage.category)
        self.assertTrue(triage.should_rerun_generator)

    def test_generator_normalizes_detail_modal_and_close_to_shape_agnostic_actions(self) -> None:
        plan = parse_action_plan_json(
            r'''
            {
              "steps": [
                {"action":"click_table_row_action","row":1,"actionText":"View details"},
                {"action":"expect_modal_open","title":"Details"},
                {"action":"close_modal","title":"Details"},
                {"action":"expect_modal_closed","title":"Details"}
              ]
            }
            '''
        )

        normalized, changed = normalize_detail_presentation_actions(plan)
        code = render_playwright_test(self.task, normalized)

        self.assertTrue(changed)
        self.assertEqual(
            ["click_table_row_action", "expect_page_or_panel_contains", "return_from_detail"],
            [step.action for step in normalized.steps],
        )
        self.assertIn("activePage = await clickTableRowAction", code)
        self.assertIn("expectPageOrPanelContains", code)
        self.assertIn("activePage = await returnFromDetail", code)
        self.assertNotIn("await expectModalOpen", code)

    def test_detail_action_semantic_and_aliases_trigger_shape_agnostic_normalization(self) -> None:
        plan = parse_action_plan_json(
            r'''
            {
              "steps": [
                {
                  "action":"click_table_row_action",
                  "row":1,
                  "actionSemantic":"view-detail",
                  "acceptedActionNames":["查看详情","详情","查看"]
                },
                {"action":"expect_modal_open","title":"查看详情"},
                {"action":"close_modal","title":"查看详情"},
                {"action":"expect_modal_closed","title":"查看详情"}
              ]
            }
            '''
        )

        normalized, changed = normalize_detail_presentation_actions(plan)

        self.assertTrue(changed)
        self.assertEqual(
            ["click_table_row_action", "expect_page_or_panel_contains", "return_from_detail"],
            [step.action for step in normalized.steps],
        )

    def test_explicit_modal_shape_requirement_is_preserved(self) -> None:
        plan = parse_action_plan_json(
            '{"steps":[{"action":"click_text","text":"View details"},{"action":"expect_modal_open","title":"Details"}]}'
        )

        normalized, changed = normalize_detail_presentation_actions(
            plan,
            plan_text="The detail must open in a modal; verify the modal presentation itself.",
        )

        self.assertFalse(changed)
        self.assertEqual("expect_modal_open", normalized.steps[-1].action)

    def test_healer_rejects_modal_only_candidate_when_snapshot_proves_detail_page(self) -> None:
        modal_only_code = '''
import { test, expect } from '@playwright/test';
import { expectModalOpen } from '../helpers';
test('detail', async ({ page }) => {
  await expectModalOpen(page, { title: 'Details' });
  await expect(page.locator('.ant-modal, .ant-drawer').first()).toBeVisible();
});
'''
        generalized_code = '''
import { test } from '@playwright/test';
import { expectPageOrPanelContains } from '../helpers';
test('detail', async ({ page }) => {
  await expectPageOrPanelContains(page, ['Details', 'Application content']);
});
'''

        self.assertTrue(code_uses_modal_only_detail_oracle(modal_only_code))
        self.assertIn("modal/drawer", _validate_healer_code(modal_only_code, DETAIL_FAILURE_CONTEXT) or "")
        self.assertIsNone(_validate_healer_code(generalized_code, DETAIL_FAILURE_CONTEXT))

    def test_deterministic_healer_fallback_rebuilds_detail_contract(self) -> None:
        action_dsl = r'''
        {
          "steps": [
            {"action":"click_table_row_action","row":1,"actionText":"View details"},
            {"action":"expect_modal_open","title":"Details"},
            {"action":"close_modal","title":"Details"},
            {"action":"expect_modal_closed","title":"Details"}
          ]
        }
        '''
        original = render_playwright_test(self.task, parse_action_plan_json(action_dsl))

        repaired, _, _, error = _deterministic_healer_fallback(
            task=self.task,
            action_dsl=action_dsl,
            generated_code=original,
            failure_context=DETAIL_FAILURE_CONTEXT,
        )

        self.assertIsNone(error)
        self.assertIn("expectPageOrPanelContains", repaired)
        self.assertIn("returnFromDetail", repaired)
        self.assertNotIn("await expectModalOpen", repaired)

    def test_same_detail_failure_has_one_semantic_recovery_key(self) -> None:
        first = RunnerResult(success=False, summary="modal detail failed at line 56")
        second = RunnerResult(success=False, summary="drawer detail failed at line 91")

        self.assertEqual(
            _recovery_semantic_failure_key(first, "detail_presentation_mismatch"),
            _recovery_semantic_failure_key(second, "detail_presentation_mismatch"),
        )
        recovery_plan = _generator_recovery_plan("original plan", "detail_presentation_mismatch", DETAIL_FAILURE_CONTEXT)
        self.assertIn("expect_page_or_panel_contains", recovery_plan)
        self.assertIn("return_from_detail", recovery_plan)
        self.assertIn("overrides an earlier guessed presentation shape", recovery_plan)

    def test_platform_bundle_includes_return_from_detail_helper(self) -> None:
        plan = parse_action_plan_json(
            '{"steps":[{"action":"click_text","text":"View details"},{"action":"expect_page_or_panel_contains","texts":["Details"]},{"action":"return_from_detail","title":"Details"}]}'
        )
        source = render_playwright_test(self.task, plan)
        bundled = to_platform_playwright_source(source)

        self.assertIn("returnFromDetail", bundled)
        self.assertNotIn("from '../helpers'", bundled)
        self.assertNotIn("from './modal'", bundled)


if __name__ == "__main__":
    unittest.main()
