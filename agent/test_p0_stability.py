from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent.action_codegen import render_playwright_test
from agent.action_models import (
    ActionPlan,
    BusinessKeyRowMatch,
    CaptureOrderNumber,
    ClickMenuItem,
    ClickSidebarItem,
    ClickTableRowAction,
    ClickText,
    ColumnValueRowMatch,
    ExpandSidebarGroup,
    ExpectPageOrPanelContains,
    ExpectTextVisible,
    ExpectUrlContains,
    LoginWithFields,
    MultiColumnRowMatch,
    PositionRowMatch,
    Search,
    SearchAndSelect,
)
from agent.action_schema import (
    FinalDslValidationError,
    action_plan_metadata,
    action_plan_to_json,
    normalize_runtime_action_plan,
)
from agent.generator_risk import (
    analyze_action_plan,
    analyze_generated_code,
    analyze_generator_risks,
    blocking_findings,
)
from agent.generator import _enrich_table_row_action_from_plan
from agent.healer_strategy import repair_action_plan_from_failure, select_repair_strategy
from agent.run_artifacts import save_run_artifact
from agent.runner import (
    run_playwright_runner,
    validate_generated_code_for_runner,
    validate_generated_code_syntax_for_runner,
)
from agent.runner_diagnostics import (
    ACTIVE_PAGE_CONTEXT_PREFIX,
    STRUCTURED_FAILURE_PREFIX,
    classify_runner_failure,
)
from agent.schemas import RunnerResult, TestTask


class GeneratorRiskRulesTest(unittest.TestCase):
    def test_g001_rejects_fuzzy_text_plus_first(self) -> None:
        code = "await page.getByText('订单', { exact: false }).first().click();"
        self.assertIn("G001", {finding.rule_id for finding in analyze_generated_code(code)})

    def test_g002_requires_menu_helper_for_planner_menu_target(self) -> None:
        plan = ActionPlan(steps=[ClickText(action="click_text", text="订单")])
        findings = analyze_action_plan(plan, "- 目标名称：订单\n- 目标类型：sidebar-group\n- 作用域：左侧栏")
        self.assertIn("G002", {finding.rule_id for finding in blocking_findings(findings)})

    def test_g003_rejects_global_table_action_selection(self) -> None:
        code = "await page.getByRole('button', { name: '详情' }).first().click();"
        self.assertIn("G003", {finding.rule_id for finding in analyze_generated_code(code)})

    def test_g004_rejects_fixed_serial_for_dynamic_order(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickTableRowAction(
                    action="click_table_row_action",
                    serial="6",
                    actionText="查看",
                )
            ]
        )
        findings = analyze_action_plan(plan, "查看本次创建的目标订单")
        self.assertIn("G004", {finding.rule_id for finding in blocking_findings(findings)})

        code = render_playwright_test(
            TestTask(instruction="查看本次创建的目标订单", llm_provider="openai", llm_model="test"),
            plan,
        )
        runner_error = validate_generated_code_for_runner(
            code,
            check_runtime_env=False,
            business_context="查看本次创建的目标订单",
        )
        self.assertIn("G004", runner_error or "")

    def test_explicit_serial_is_a_column_equals_match_and_is_not_globally_rejected(self) -> None:
        step = _enrich_table_row_action_from_plan(
            "查看统一订单序号 6 的详情",
            ClickTableRowAction(action="click_table_row_action", serial="6", actionText="详情"),
        )
        self.assertIsInstance(step.row_match, ColumnValueRowMatch)
        self.assertEqual(step.row_match.column, "序号")
        self.assertEqual(step.row_match.operator, "equals")
        self.assertEqual(step.row_match.value, "6")
        self.assertIsNone(step.serial)
        findings = analyze_action_plan(ActionPlan(steps=[step]), "查看统一订单序号 6 的详情")
        self.assertNotIn("G004", {finding.rule_id for finding in blocking_findings(findings)})
        code = render_playwright_test(
            TestTask(instruction="查看统一订单序号 6 的详情", llm_provider="openai", llm_model="test"),
            ActionPlan(steps=[step]),
        )
        self.assertIn('type: "column-value"', code)
        self.assertIn('column: "序号"', code)
        self.assertIn('operator: "equals"', code)
        self.assertIn('value: "6"', code)

    def test_position_requires_an_explicit_nth_record_requirement(self) -> None:
        step = ClickTableRowAction(
            action="click_table_row_action",
            rowMatch=PositionRowMatch(type="position", position=2),
            actionText="详情",
        )
        explicit = analyze_action_plan(ActionPlan(steps=[step]), "查看第 2 条记录的详情")
        implicit = analyze_action_plan(ActionPlan(steps=[step]), "查看目标订单的详情")
        self.assertNotIn("G004", {finding.rule_id for finding in blocking_findings(explicit)})
        self.assertIn("G004", {finding.rule_id for finding in blocking_findings(implicit)})

    def test_business_key_and_multi_column_row_matches_render_structurally(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch=BusinessKeyRowMatch(
                        type="business-key",
                        column="订单号",
                        operator="equals",
                        valueFromContext="createdOrderNumber",
                    ),
                    actionText="详情",
                ),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch=MultiColumnRowMatch(
                        type="multi-column",
                        conditions=[
                            ColumnValueRowMatch(type="column-value", column="状态", operator="equals", value="待处理"),
                            ColumnValueRowMatch(type="column-value", column="客户", operator="equals", value="乙"),
                        ],
                    ),
                    actionText="查看",
                ),
            ]
        )
        code = render_playwright_test(
            TestTask(instruction="按业务键和多列查看订单", llm_provider="openai", llm_model="test"),
            plan,
        )
        self.assertIn('type: "business-key"', code)
        self.assertIn('requireRunContextValue(runContext, "createdOrderNumber")', code)
        self.assertIn('type: "multi-column"', code)
        self.assertIn('column: "状态"', code)
        self.assertIn('column: "客户"', code)

    def test_g005_reports_missing_postcondition(self) -> None:
        plan = ActionPlan(steps=[ClickText(action="click_text", text="提交")])
        finding = next(item for item in analyze_action_plan(plan) if item.rule_id == "G005")
        self.assertEqual(finding.severity, "error")

    def test_g006_rejects_unscoped_high_frequency_text_click(self) -> None:
        code = "await activePage.getByText('详情').click();"
        self.assertIn("G006", {finding.rule_id for finding in analyze_generated_code(code)})

    def test_g007_rejects_structural_css_order(self) -> None:
        code = "await page.locator('.el-menu > div:nth-child(2)').click();"
        self.assertIn("G007", {finding.rule_id for finding in analyze_generated_code(code)})

    def test_g008_rejects_text_click_without_ambiguity_handling(self) -> None:
        code = "await page.getByText('Open').click();"
        self.assertIn("G008", {finding.rule_id for finding in analyze_generated_code(code)})

    def test_click_text_allow_any_requires_scope_text(self) -> None:
        with self.assertRaisesRegex(ValueError, "allowAny=true requires scopeText"):
            ClickText(action="click_text", text="\u67e5\u770b", allowAny=True)

    def test_click_text_scope_and_allow_any_round_trip_and_render(self) -> None:
        scope_text = "\u6d88\u606f\u5217\u8868"
        action_text = "\u67e5\u770b"
        plan = ActionPlan(
            steps=[
                ClickText(
                    action="click_text",
                    text=action_text,
                    scopeText=f"  {scope_text}  ",
                    allowAny=True,
                )
            ]
        )

        self.assertEqual(plan.steps[0].scope_text, scope_text)
        payload = json.loads(action_plan_to_json(plan))
        self.assertEqual(payload["steps"][0]["scopeText"], scope_text)
        self.assertIs(payload["steps"][0]["allowAny"], True)

        code = render_playwright_test(
            TestTask(
                instruction=f"\u4ece{scope_text}\u4e2d\u4efb\u610f\u9009\u62e9\u4e00\u4e2a{action_text}\u52a8\u4f5c",
                llm_provider="openai",
                llm_model="test",
            ),
            plan,
        )
        self.assertIn(
            f'activePage = await clickTextAndMaybeSwitchPage(activePage, "{action_text}", {{',
            code,
        )
        self.assertIn(f'scopeText: "{scope_text}"', code)
        self.assertIn("allowAny: true", code)

    def test_click_text_default_codegen_keeps_ambiguity_safe_helper_call(self) -> None:
        action_text = "\u67e5\u770b"
        code = render_playwright_test(
            TestTask(instruction=action_text, llm_provider="openai", llm_model="test"),
            ActionPlan(steps=[ClickText(action="click_text", text=action_text)]),
        )

        self.assertIn(
            f'activePage = await clickTextAndMaybeSwitchPage(activePage, "{action_text}");',
            code,
        )
        self.assertNotIn("allowAny", code)

    def test_g012_rejects_scope_text_concatenated_with_record_body(self) -> None:
        scope_text = (
            "\u6d88\u606f\u5217\u8868 \u7f51\u683c\u5de1\u67e5\u8ba1\u5212\u63d0\u9192 "
            "\u672c\u5468\u5185\u5e94\u5de1\u67973\u6b21\uff0c\u8bf7\u53ca\u65f6\u5b8c\u6210\u5de1\u67e5\u4efb\u52a1\u3002"
        )
        findings = analyze_action_plan(
            ActionPlan(
                steps=[
                    ClickText(
                        action="click_text",
                        text="\u67e5\u770b",
                        scopeText=scope_text,
                        allowAny=True,
                    )
                ]
            )
        )

        finding = next(item for item in findings if item.rule_id == "G012")
        self.assertEqual("error", finding.severity)
        self.assertIn("scopeText", finding.message)
        self.assertIn("\u6d88\u606f\u5217\u8868", finding.recommendation)

    def test_g012_allows_short_semantic_region_labels_including_spaces(self) -> None:
        for scope_text in ("\u8ba2\u5355\u7ba1\u7406\u5217\u8868", "Pending orders"):
            with self.subTest(scope_text=scope_text):
                findings = analyze_action_plan(
                    ActionPlan(
                        steps=[
                            ClickText(
                                action="click_text",
                                text="\u67e5\u770b",
                                scopeText=scope_text,
                                allowAny=True,
                            )
                        ]
                    )
                )
                self.assertNotIn("G012", {item.rule_id for item in findings})

    def test_g009_rejects_unscoped_fuzzy_text_for_every_locator_use(self) -> None:
        snippets = (
            "await expect(activePage.getByText('统一订单', { exact: false })).toBeVisible();",
            "await activePage.getByText('统一订单').waitFor({ state: 'visible' });",
            "const marker = page.getByText('统一订单'); await expect(marker).toContainText('订单');",
            "await expect(page.getByText(\n  '统一订单',\n  { exact: false },\n)).toHaveText('统一订单');",
        )
        for code in snippets:
            with self.subTest(code=code):
                self.assertIn("G009", {finding.rule_id for finding in analyze_generated_code(code)})

    def test_g010_rejects_non_unique_page_name_even_with_exact_text(self) -> None:
        code = "await expect(activePage.getByText('统一订单', { exact: true })).toBeVisible();"
        self.assertIn("G010", {finding.rule_id for finding in analyze_generated_code(code)})

    def test_g010_accepts_navigation_marker_when_paired_with_fresh_url_checkpoint(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickMenuItem(action="click_menu_item", text="Orders"),
                ExpectUrlContains(action="expect_url_contains", text="/orders/list"),
                ExpectTextVisible(action="expect_text_visible", text="Orders"),
            ]
        )

        self.assertNotIn("G010", {finding.rule_id for finding in analyze_action_plan(plan)})

    def test_g010_does_not_reuse_url_checkpoint_across_later_navigation(self) -> None:
        plan = ActionPlan(
            steps=[
                ExpectUrlContains(action="expect_url_contains", text="/workbench"),
                ClickMenuItem(action="click_menu_item", text="Orders"),
                ExpectTextVisible(action="expect_text_visible", text="Orders"),
            ]
        )

        self.assertIn("G010", {finding.rule_id for finding in analyze_action_plan(plan)})

    def test_search_context_check_does_not_depend_on_a_previous_table_step(self) -> None:
        plan = ActionPlan(
            steps=[
                Search(
                    action="search",
                    label="订单号",
                    valueFromContext="createdOrderNumber",
                )
            ]
        )
        findings = analyze_action_plan(plan)
        self.assertIn("G004", {finding.rule_id for finding in blocking_findings(findings)})

    def test_unified_order_navigation_uses_url_and_unique_business_marker(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickSidebarItem(
                    action="click_sidebar_item",
                    text="统一订单",
                    expectedUrlContains="unified-order",
                    expectedText="全部订单",
                )
            ]
        )
        code = render_playwright_test(
            TestTask(
                instruction="从订单菜单进入统一订单，并确认全部订单业务区。",
                llm_provider="openai",
                llm_model="test",
            ),
            plan,
        )

        self.assertEqual([], blocking_findings(analyze_generator_risks(plan, code)))
        self.assertIn('expectedUrlContains: "unified-order"', code)
        self.assertIn('expectedText: "全部订单"', code)
        self.assertNotIn("getByText('统一订单'", code)
        self.assertNotIn('getByText("统一订单"', code)
        self.assertNotIn(".first()", code)
        self.assertIsNone(validate_generated_code_syntax_for_runner(code))

    def test_same_named_sidebar_child_is_scoped_to_expanded_parent(self) -> None:
        plan = ActionPlan(
            steps=[
                ExpandSidebarGroup(
                    action="expand_sidebar_group",
                    text="投诉建议",
                    expectedChild="投诉建议管理",
                ),
                ClickSidebarItem(action="click_sidebar_item", text="投诉建议"),
            ]
        )

        normalized = normalize_runtime_action_plan(plan)
        parent, child = normalized.steps
        self.assertIsInstance(parent, ExpandSidebarGroup)
        self.assertIsInstance(child, ClickSidebarItem)
        self.assertEqual("投诉建议", parent.expected_child)
        self.assertEqual("投诉建议", child.parent_name)

        code = render_playwright_test(
            TestTask(instruction="展开投诉建议后点击同名子菜单。", llm_provider="openai", llm_model="test"),
            normalized,
        )
        self.assertIn('expectedChild: "投诉建议"', code)
        self.assertIn('parentName: "投诉建议"', code)

    def test_business_actions_are_guarded_with_explicit_planner_portal_and_safe_recovery_path(self) -> None:
        plan = ActionPlan(
            steps=[
                LoginWithFields(action="login_with_fields"),
                ClickText(action="click_text", text="政务门户"),
                SearchAndSelect(
                    action="search_and_select",
                    label="输入关键字进行搜索",
                    value="乡村文旅",
                    resultText="乡村文旅",
                ),
                ClickSidebarItem(
                    action="click_sidebar_item",
                    text="统一订单",
                    expectedUrlContains="unified-order",
                    expectedText="订单号",
                ),
                ClickTableRowAction(
                    action="click_table_row_action",
                    serial="6",
                    actionText="查看",
                ),
            ]
        )
        code = render_playwright_test(
            TestTask(
                instruction="登录并按计划进入目标门户后继续业务流程。",
                llm_provider="openai",
                llm_model="test",
            ),
            plan,
            planner_context="登录后选择政务门户，搜索并进入乡村文旅。",
        )

        portal_click = code.index('clickTextAndMaybeSwitchPage(activePage, "政务门户")')
        first_guard = code.index("activePage = await ensureExecutionContext")
        self.assertLess(portal_click, first_guard)
        self.assertGreaterEqual(code.count("activePage = await ensureExecutionContext"), 3)
        self.assertIn('portalName: "政务门户"', code)
        self.assertIn('searchLabel: "输入关键字进行搜索"', code)
        self.assertIn('"action": "search_and_select"', code)
        self.assertIn('"action": "click_sidebar_item"', code)
        self.assertNotIn("getByRole('textbox').first()", code)
        self.assertIsNone(validate_generated_code_syntax_for_runner(code))

    def test_context_driven_order_plan_renders_without_blocking_risk(self) -> None:
        plan = ActionPlan(
            steps=[
                CaptureOrderNumber(
                    action="capture_order_number",
                    label="订单号",
                    sourceType="network-response",
                    sourceRef="POST /orders -> data.orderNo",
                    evidenceRef="observed response data.orderNo",
                ),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowTextFromContext="createdOrderNumber",
                    actionSemantic="view-detail",
                    acceptedActionNames=["详情", "查看详情", "查看"],
                    postconditionFromContext=["createdOrderNumber"],
                ),
            ]
        )
        code = render_playwright_test(
            TestTask(instruction="查看本次创建订单", llm_provider="openai", llm_model="test"),
            plan,
        )
        findings = analyze_generator_risks(plan, code, "查看本次创建订单 createdOrderNumber")
        self.assertEqual(blocking_findings(findings), [])
        self.assertIn('requireRunContextValue(runContext, "createdOrderNumber")', code)
        metadata = action_plan_metadata(plan)
        self.assertEqual(metadata["business_context_variables"], ["createdOrderNumber"])
        self.assertIn("clickTableRowAction", metadata["required_helpers"])
        self.assertEqual(
            metadata["context_data_flow"]["producers"][0]["sourceType"],
            "network-response",
        )

    def test_orphaned_order_context_capture_is_blocked_before_runner(self) -> None:
        plan = ActionPlan(
            steps=[CaptureOrderNumber(action="capture_order_number", label="订单号")]
        )
        with self.assertRaises(FinalDslValidationError) as raised:
            render_playwright_test(
                TestTask(instruction="进入现场售票页面", llm_provider="openai", llm_model="test"),
                plan,
            )
        self.assertIn("FINAL_DSL_VALIDATION_REJECTED", str(raised.exception))

    def test_unresolved_assertion_placeholder_is_blocked_before_runner(self) -> None:
        plan = ActionPlan(
            steps=[ExpectTextVisible(action="expect_text_visible", text="knownMessageText")]
        )

        with self.assertRaises(FinalDslValidationError) as raised:
            render_playwright_test(
                TestTask(instruction="检查已知消息记录", llm_provider="openai", llm_model="test"),
                plan,
            )

        self.assertIn("unresolved placeholder", str(raised.exception))
        self.assertIn("TEST_DATA_REQUIRED", str(raised.exception))

    def test_real_english_assertion_literal_remains_valid(self) -> None:
        plan = ActionPlan(
            steps=[ExpectTextVisible(action="expect_text_visible", text="Submit")]
        )

        code = render_playwright_test(
            TestTask(instruction="Verify Submit is visible", llm_provider="openai", llm_model="test"),
            plan,
        )

        self.assertIn('"Submit"', code)

    def test_context_consumer_requires_evidence_backed_producer(self) -> None:
        plan = ActionPlan(
            steps=[
                CaptureOrderNumber(action="capture_order_number", label="任意标签"),
                Search(action="search", label="订单查询", valueFromContext="createdOrderNumber"),
            ]
        )
        with self.assertRaises(FinalDslValidationError) as raised:
            render_playwright_test(
                TestTask(instruction="查询本次创建记录", llm_provider="openai", llm_model="test"),
                plan,
            )
        self.assertIn("sourceRef is required", str(raised.exception))

    def test_runner_preflight_repeats_generator_risk_check(self) -> None:
        code = """import { test } from '@playwright/test';
import { clickTextAndMaybeSwitchPage } from '../helpers';
test('risk', async ({ page }) => {
  await page.getByText('订单', { exact: false }).first().click();
});
"""
        error = validate_generated_code_for_runner(code, check_runtime_env=False)
        self.assertIsNotNone(error)
        self.assertIn("G001", error or "")

        result = run_playwright_runner(
            generated_code=code,
            initial_url="https://example.test",
            instruction="click order",
        )
        self.assertFalse(result.success)
        self.assertEqual(result.failure_diagnostics[0].failure_type, "GENERATOR_RISK_REJECTED")
        self.assertIn("结构化失败诊断", result.report_markdown)

    def test_final_ts_gate_rejects_legacy_label_only_capture(self) -> None:
        code = '''import { test } from '@playwright/test';
import { captureOrderNumber, createRunContext } from '../helpers';
test('legacy capture', async ({ page }) => {
  const runContext = createRunContext();
  await captureOrderNumber(page, runContext, {
    label: '任意展示标签', contextKey: 'createdOrderNumber', sourceType: '', sourceRef: '', evidenceRef: '',
  });
});
'''

        error = validate_generated_code_for_runner(code, check_runtime_env=False)

        self.assertIn("FINAL_TS_VALIDATION_REJECTED", error or "")


class RunnerDiagnosticsTest(unittest.TestCase):
    def test_parses_helper_candidate_diagnostic(self) -> None:
        payload = {
            "failure_type": "LOCATOR_AMBIGUOUS",
            "failure_stage": "expand_sidebar_group",
            "message": "two candidates",
            "candidate_count": 2,
            "visible_count": 2,
            "candidates": [
                {"text": "订单", "visible": True, "enabled": True, "exact": True, "scope": "sidebar", "strategy": "menuitem", "score": 140},
                {"text": "订单", "visible": True, "enabled": True, "exact": True, "scope": "sidebar", "strategy": "menuitem", "score": 140},
            ],
        }
        diagnostics = classify_runner_failure(
            f"Error: {STRUCTURED_FAILURE_PREFIX}{json.dumps(payload, ensure_ascii=False)}\nstack"
        )
        self.assertEqual(diagnostics[0].failure_type, "LOCATOR_AMBIGUOUS")
        self.assertEqual(diagnostics[0].candidate_count, 2)
        self.assertEqual(len(diagnostics[0].candidates), 2)

    def test_structured_helper_diagnostic_is_enriched_with_generated_stack_location(self) -> None:
        payload = {
            "failure_type": "LOCATOR_NOT_FOUND",
            "failure_stage": "expand_sidebar_group",
            "message": "No candidate matched the semantic target.",
        }
        output = (
            f"Error: {STRUCTURED_FAILURE_PREFIX}{json.dumps(payload, ensure_ascii=False)}\n"
            "at expandSidebarGroup (M:/repo/tests/helpers/menu.ts:51:18)\n"
            "at M:/repo/tests/generated/site-inspection.spec.ts:83:5\n"
            "Location: M:/repo/tests/generated/site-inspection.spec.ts:31:5\n"
        )

        diagnostic = classify_runner_failure(output)[0]

        self.assertEqual("expand_sidebar_group", diagnostic.failure_stage)
        self.assertEqual(
            "M:/repo/tests/generated/site-inspection.spec.ts:83:5",
            diagnostic.code_location,
        )

    def test_preserves_logical_and_dom_clone_table_candidate_counts(self) -> None:
        payload = {
            "failure_type": "LOCATOR_AMBIGUOUS",
            "failure_stage": "click_table_row_action_row",
            "message": "two logical rows and two fixed clones",
            "candidate_count": 2,
            "logical_candidate_count": 2,
            "dom_clone_count": 2,
            "dom_candidate_count": 4,
            "original_strategy": {
                "type": "column-value",
                "columns": ["状态"],
                "conditions": [{"column": "状态", "operator": "contains", "value": "待"}],
                "exact": False,
            },
        }
        diagnostic = classify_runner_failure(
            f"Error: {STRUCTURED_FAILURE_PREFIX}{json.dumps(payload, ensure_ascii=False)}"
        )[0]
        self.assertEqual(diagnostic.candidate_count, 2)
        self.assertEqual(diagnostic.logical_candidate_count, 2)
        self.assertEqual(diagnostic.dom_clone_count, 2)
        self.assertEqual(diagnostic.dom_candidate_count, 4)
        self.assertFalse(diagnostic.original_strategy["exact"])

    def test_classifies_generic_hidden_locator_failure(self) -> None:
        diagnostics = classify_runner_failure("Error: element is not visible in helpers/menu.ts")
        self.assertEqual(diagnostics[0].failure_type, "LOCATOR_HIDDEN")
        self.assertEqual(diagnostics[0].failure_stage, "menu")

    def test_classifies_search_failure_on_visible_portal_chooser_from_active_page(self) -> None:
        output = """Running M:/repo/tests/generated/portal-search.spec.ts:31:5
Error: no unique high-confidence candidate was found for search field
at findStableSearchField (M:/repo/tests/helpers/searchLocator.ts:70:9)
at searchByLabel (M:/repo/tests/helpers/searchLocator.ts:29:17)
at searchAndSelectResult (M:/repo/tests/helpers/searchSelection.ts:21:3)
at M:/repo/tests/generated/portal-search.spec.ts:51:18
  > 51 | activePage = await searchAndSelectResult(activePage, { label: '输入关键字进行搜索', value: '乡村文旅', resultText: '乡村文旅' });
# Active Page ARIA Snapshot
- heading "欢迎使用"
- textbox "用户名"
- textbox "密码"
- textbox "验证码"
- button "登录"
- generic "请选择门户"
- generic "运营门户"
- generic "政务门户"
- generic "指挥中心"
"""
        context = {
            "current_url": "https://platform.example.test/#/login",
            "page_title": "数字乡村平台 - 登录",
            "screenshot_path": "M:/evidence/active-page-failure.png",
            "page_snapshot_path": "M:/evidence/active-page-snapshot.txt",
        }

        diagnostic = classify_runner_failure(
            output,
            ACTIVE_PAGE_CONTEXT_PREFIX + json.dumps(context, ensure_ascii=False),
        )[0]

        self.assertEqual("PORTAL_SELECTION_REQUIRED", diagnostic.failure_type)
        self.assertEqual("searchAndSelectResult", diagnostic.failure_stage)
        self.assertEqual(3, diagnostic.candidate_count)
        self.assertEqual("https://platform.example.test/#/login", diagnostic.current_url)
        self.assertEqual("数字乡村平台 - 登录", diagnostic.page_title)
        self.assertEqual(
            "M:/repo/tests/generated/portal-search.spec.ts:51:18",
            diagnostic.code_location,
        )

    def test_classifies_business_action_on_login_form_as_auth_not_ready(self) -> None:
        context = {
            "current_url": "https://platform.example.test/#/login",
            "page_title": "Platform Login",
        }
        diagnostic = classify_runner_failure(
            "Error: could not find menu item\nat clickSidebarItem (M:/repo/tests/helpers/menu.ts:90:5)\n"
            "at M:/repo/tests/generated/menu.spec.ts:42:3\n"
            "# Active Page Snapshot\n- textbox Username\n- textbox Password\n- button Login",
            ACTIVE_PAGE_CONTEXT_PREFIX + json.dumps(context),
        )[0]

        self.assertEqual("AUTH_STATE_NOT_READY", diagnostic.failure_type)
        self.assertEqual("clickSidebarItem", diagnostic.failure_stage)

    def test_explicit_invalid_credentials_override_generic_login_locator_classification(self) -> None:
        context = {
            "current_url": "https://platform.example.test/#/login",
            "page_title": "数字乡村平台 - 登录",
        }
        diagnostic = classify_runner_failure(
            "Error: HUMAN_BLOCKED:CREDENTIALS_INVALID 登录页面明确报告用户名或密码无效。\n"
            "at loginWithFields (M:/repo/tests/helpers/login.ts:90:5)\n"
            "at M:/repo/tests/generated/login.spec.ts:53:18",
            ACTIVE_PAGE_CONTEXT_PREFIX + json.dumps(context, ensure_ascii=False),
        )[0]

        self.assertEqual("AUTH_STATE_NOT_READY", diagnostic.failure_type)
        self.assertEqual("loginWithFields", diagnostic.failure_stage)
        self.assertEqual("CREDENTIALS_INVALID", diagnostic.semantic_target["blockedReason"])
        self.assertEqual(
            "request_human_auth_or_permission_resolution",
            diagnostic.recommended_repair,
        )

    def test_login_helper_timeout_with_generic_chooser_cards_is_portal_selection_required(self) -> None:
        context = {
            "current_url": "https://platform.example.test/#/login",
            "page_title": "Platform Login",
        }
        diagnostic = classify_runner_failure(
            "Error: Login did not reach a post-login state within 60000ms.\n"
            "at loginWithFields (M:/repo/tests/helpers/login.ts:103:14)\n"
            "# Active Page ARIA Snapshot\n"
            "- textbox Username\n"
            "- textbox Password\n"
            "- button Login\n"
            "- text: Select workspace\n"
            "- generic [cursor=pointer]: Orchid Test Space\n"
            "- generic [cursor=pointer]: Cobalt Test Space",
            ACTIVE_PAGE_CONTEXT_PREFIX + json.dumps(context),
        )[0]

        self.assertEqual("PORTAL_SELECTION_REQUIRED", diagnostic.failure_type)
        self.assertEqual("loginWithFields", diagnostic.failure_stage)
        self.assertEqual(2, diagnostic.candidate_count)
        self.assertEqual("Orchid Test Space", diagnostic.candidates[0]["text"])

    def test_classifies_failed_precondition_after_recovery_as_navigation_not_completed(self) -> None:
        context = {
            "current_url": "https://platform.example.test/#/workbench",
            "page_title": "工作台",
        }
        diagnostic = classify_runner_failure(
            "AGENT_EXECUTION_CONTEXT_RECOVERED:{\"action\":\"search\"}\n"
            "Error: no unique high-confidence candidate was found\n"
            "at searchByLabel (M:/repo/tests/helpers/searchLocator.ts:29:17)\n"
            "at M:/repo/tests/generated/search.spec.ts:44:3",
            ACTIVE_PAGE_CONTEXT_PREFIX + json.dumps(context, ensure_ascii=False),
        )[0]

        self.assertEqual("NAVIGATION_NOT_COMPLETED", diagnostic.failure_type)
        self.assertEqual("searchByLabel", diagnostic.failure_stage)

    def test_classifies_missing_table_surface_as_precondition_not_met(self) -> None:
        context = {
            "current_url": "https://platform.example.test/#/home",
            "page_title": "首页",
        }
        diagnostic = classify_runner_failure(
            "Error: required table surface was not found; execution precondition was not met\n"
            "at clickTableRowAction (M:/repo/tests/helpers/table.ts:500:9)\n"
            "at M:/repo/tests/generated/table.spec.ts:61:3",
            ACTIVE_PAGE_CONTEXT_PREFIX + json.dumps(context, ensure_ascii=False),
        )[0]

        self.assertEqual("PRECONDITION_NOT_MET", diagnostic.failure_type)
        self.assertEqual("clickTableRowAction", diagnostic.failure_stage)

    def test_helper_source_constants_do_not_reclassify_closed_page_failure(self) -> None:
        context = {
            "current_url": "",
            "page_title": "",
            "page_index": 0,
            "page_count": 0,
        }
        diagnostic = classify_runner_failure(
            "Error: locator.evaluateAll: Target page, context or browser has been closed\n"
            "at ensureExecutionContext (M:/repo/tests/helpers/executionContext.ts:155:9)\n"
            "at M:/repo/tests/generated/closed.spec.ts:128:18\n"
            "# Test source\n"
            'const marker = "NAVIGATION_NOT_COMPLETED"; await searchAndSelectResult(page, options);',
            ACTIVE_PAGE_CONTEXT_PREFIX + json.dumps(context),
        )[0]

        self.assertEqual("NEW_PAGE_NOT_CAPTURED", diagnostic.failure_type)
        self.assertEqual("ensureExecutionContext", diagnostic.failure_stage)

    def test_modal_postcondition_uses_helper_call_and_actual_generated_stack_location(self) -> None:
        output = """Error: Expected modal or drawer containing \"查看详情\" to be visible
at helpers/modal.ts:158:6
161 | export async function closeModal(page: Page): Promise<void> {
at expectModalOpen (M:/repo/tests/helpers/modal.ts:158:6)
at M:/repo/tests/generated/site-inspection.spec.ts:102:26
Location: M:/repo/tests/generated/site-inspection.spec.ts:31:5
"""
        diagnostic = classify_runner_failure(output)[0]

        self.assertEqual("POSTCONDITION_FAILED", diagnostic.failure_type)
        self.assertEqual("expectModalOpen", diagnostic.failure_stage)
        self.assertEqual(
            "M:/repo/tests/generated/site-inspection.spec.ts:102:26",
            diagnostic.code_location,
        )

    @staticmethod
    def _native_three_candidate_error() -> str:
        return """Error: expect.toBeVisible: strict mode violation: getByText('统一订单', { exact: false }) resolved to 3 elements:
    1) <span>统一订单</span> aka getByRole('menuitem', { name: '统一订单' })
    2) <div class="breadcrumb">统一订单</div> aka getByText('统一订单').nth(1)
    3) <div role="tab">统一订单</div> aka getByRole('tab', { name: '统一订单' })

    at M:/repo/tests/generated/unified-order.spec.ts:42:76

  > 42 | await expect(activePage.getByText('统一订单', { exact: false })).toBeVisible();
"""

    def test_parses_native_strict_mode_three_candidates_and_active_page(self) -> None:
        active_context = {
            "current_url": "https://travel.example.test/#/unified-order",
            "page_title": "统一订单 - 乡村文旅",
            "screenshot_path": "M:/evidence/active-page-failure.png",
            "page_snapshot_path": "M:/evidence/active-page-snapshot.txt",
        }
        diagnostic = classify_runner_failure(
            self._native_three_candidate_error(),
            ACTIVE_PAGE_CONTEXT_PREFIX + json.dumps(active_context, ensure_ascii=False),
        )[0]

        self.assertEqual("LOCATOR_AMBIGUOUS", diagnostic.failure_type)
        self.assertEqual("text_assertion", diagnostic.failure_stage)
        self.assertEqual(3, diagnostic.candidate_count)
        self.assertEqual(3, len(diagnostic.candidates))
        self.assertTrue(all(item.get("description") for item in diagnostic.candidates))
        self.assertTrue(all(item.get("locator") for item in diagnostic.candidates))
        self.assertEqual(
            "M:/repo/tests/generated/unified-order.spec.ts:42:76",
            diagnostic.code_location,
        )
        self.assertIn("expect(activePage.getByText", diagnostic.source_line)
        self.assertEqual(active_context["current_url"], diagnostic.current_url)
        self.assertEqual(active_context["screenshot_path"], diagnostic.screenshot_path)

    def test_runner_binds_native_strict_diagnostic_to_active_page_files(self) -> None:
        generated_code = """import { test, expect } from '@playwright/test';
test('runner active page evidence', async ({ page }) => {
  await expect(page.locator('body')).toBeVisible();
});
"""

        with TemporaryDirectory() as temporary_root:
            root = Path(temporary_root)

            def fake_run(
                command: list[str],
                **kwargs: object,
            ) -> subprocess.CompletedProcess[str]:
                env = kwargs["env"]
                assert isinstance(env, dict)
                evidence_dir = Path(str(env["PLAYWRIGHT_EVIDENCE_DIR"])) / "active-page-evidence"
                evidence_dir.mkdir(parents=True, exist_ok=True)
                screenshot_path = evidence_dir / "active-page-failure.png"
                snapshot_path = evidence_dir / "active-page-snapshot.txt"
                context_path = evidence_dir / "active-page-context.json"
                screenshot_path.write_bytes(b"p0.1 screenshot")
                snapshot_path.write_text(
                    "# Active Page Snapshot\n\nURL: https://travel.example.test/#/unified-order\n\n全部订单",
                    encoding="utf-8",
                )
                context_path.write_text(
                    json.dumps(
                        {
                            "current_url": "https://travel.example.test/#/unified-order",
                            "page_title": "统一订单 - 乡村文旅",
                            "page_index": 1,
                            "page_count": 2,
                            "screenshot_path": str(screenshot_path),
                            "page_snapshot_path": str(snapshot_path),
                            "context_path": str(context_path),
                            "error_message": "strict mode violation",
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(
                    command,
                    1,
                    stdout="",
                    stderr=self._native_three_candidate_error(),
                )

            with (
                patch("agent.runner.GENERATED_TEST_DIR", root / "tests" / "generated"),
                patch("agent.runner.RUNTIME_HELPERS_DIR", root / "tests" / "helpers"),
                patch("agent.runner.TEST_RESULTS_DIR", root / "test-results"),
                patch("agent.runner.resolve_npx_command", return_value="npx"),
                patch("agent.runner._playwright_dependency_error", return_value=None),
                patch("agent.runner._validate_generated_code", return_value=None),
                patch("agent.runner._run_cancellable_subprocess", side_effect=fake_run),
            ):
                result = run_playwright_runner(
                    generated_code=generated_code,
                    initial_url="https://fixture.example.test",
                    case_id="p01-active-page-evidence",
                    instruction="search rural travel and open unified orders",
                )

        self.assertFalse(result.success)
        self.assertEqual(1, len(result.active_page_contexts))
        self.assertEqual(1, len(result.page_snapshot_paths))
        self.assertTrue(any("active-page-failure.png" in path for path in result.screenshots))
        diagnostic = result.failure_diagnostics[0]
        self.assertEqual(3, diagnostic.candidate_count)
        self.assertEqual("text_assertion", diagnostic.failure_stage)
        self.assertEqual("https://travel.example.test/#/unified-order", diagnostic.current_url)
        self.assertIn("active-page-failure.png", diagnostic.screenshot_path)
        self.assertIn("active-page-snapshot.txt", diagnostic.page_snapshot_path)
        self.assertIn("https://travel.example.test/#/unified-order", result.report_markdown)
        self.assertTrue(any("active-page-context.json" in step for step in result.steps))
        self.assertTrue(any("active-page-snapshot.txt" in step for step in result.steps))

    def test_runner_reads_active_page_snapshot_for_portal_precondition_classification(self) -> None:
        generated_code = """import { test, expect } from '@playwright/test';
test('runner portal state', async ({ page }) => {
  await expect(page.locator('body')).toBeVisible();
});
"""
        search_error = """Error: no unique high-confidence candidate was found for search field
at findStableSearchField (M:/repo/tests/helpers/searchLocator.ts:70:9)
at searchByLabel (M:/repo/tests/helpers/searchLocator.ts:29:17)
at searchAndSelectResult (M:/repo/tests/helpers/searchSelection.ts:21:3)
at M:/repo/tests/generated/portal-search.spec.ts:51:18
"""

        with TemporaryDirectory() as temporary_root:
            root = Path(temporary_root)

            def fake_run(
                command: list[str],
                **kwargs: object,
            ) -> subprocess.CompletedProcess[str]:
                env = kwargs["env"]
                assert isinstance(env, dict)
                evidence_dir = Path(str(env["PLAYWRIGHT_EVIDENCE_DIR"])) / "active-page-evidence"
                evidence_dir.mkdir(parents=True, exist_ok=True)
                snapshot_path = evidence_dir / "active-page-snapshot.txt"
                context_path = evidence_dir / "active-page-context.json"
                snapshot_path.write_text(
                    "# Active Page ARIA Snapshot\n\n"
                    '- textbox "用户名"\n- textbox "密码"\n- textbox "验证码"\n'
                    '- button "登录"\n- generic "请选择门户"\n- generic "运营门户"\n'
                    '- generic "政务门户"\n- generic "指挥中心"\n',
                    encoding="utf-8",
                )
                context_path.write_text(
                    json.dumps(
                        {
                            "current_url": "https://platform.example.test/#/login",
                            "page_title": "数字乡村平台 - 登录",
                            "page_index": 1,
                            "page_count": 2,
                            "page_snapshot_path": str(snapshot_path),
                            "context_path": str(context_path),
                            "error_message": "search field not found",
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 1, stdout="", stderr=search_error)

            with (
                patch("agent.runner.GENERATED_TEST_DIR", root / "tests" / "generated"),
                patch("agent.runner.RUNTIME_HELPERS_DIR", root / "tests" / "helpers"),
                patch("agent.runner.TEST_RESULTS_DIR", root / "test-results"),
                patch("agent.runner.resolve_npx_command", return_value="npx"),
                patch("agent.runner._playwright_dependency_error", return_value=None),
                patch("agent.runner._validate_generated_code", return_value=None),
                patch("agent.runner._run_cancellable_subprocess", side_effect=fake_run),
            ):
                result = run_playwright_runner(
                    generated_code=generated_code,
                    initial_url="https://fixture.example.test",
                    case_id="p0final-portal-state",
                    instruction="select the government portal then search rural travel",
                )

        diagnostic = result.failure_diagnostics[0]
        self.assertEqual("PORTAL_SELECTION_REQUIRED", diagnostic.failure_type)
        self.assertEqual("searchAndSelectResult", diagnostic.failure_stage)
        self.assertEqual(3, diagnostic.candidate_count)
        self.assertEqual("https://platform.example.test/#/login", diagnostic.current_url)
        self.assertEqual("数字乡村平台 - 登录", diagnostic.page_title)
        self.assertIn("active-page-snapshot.txt", diagnostic.page_snapshot_path)

    def test_run_artifact_archives_active_page_context_and_snapshot(self) -> None:
        with TemporaryDirectory() as temporary_root:
            root = Path(temporary_root)
            source_dir = root / "test-results" / "active-page-evidence"
            source_dir.mkdir(parents=True)
            screenshot_path = source_dir / "active-page-failure.png"
            context_path = source_dir / "active-page-context.json"
            snapshot_path = source_dir / "active-page-snapshot.txt"
            screenshot_path.write_bytes(b"screenshot")
            context_path.write_text("{}", encoding="utf-8")
            snapshot_path.write_text("All Orders Business Marker", encoding="utf-8")
            result = RunnerResult(
                success=False,
                steps=[
                    f"Runner evidence file: {screenshot_path}",
                    f"Runner evidence file: {context_path}",
                    f"Runner evidence file: {snapshot_path}",
                ],
                screenshots=[str(screenshot_path)],
                active_page_contexts=[
                    {
                        "current_url": "https://travel.example.test/unified-order",
                        "context_path": str(context_path),
                        "screenshot_path": str(screenshot_path),
                        "page_snapshot_path": str(snapshot_path),
                    }
                ],
                page_snapshot_paths=[str(snapshot_path)],
            )

            with (
                patch("agent.run_artifacts.PROJECT_ROOT", root),
                patch("agent.run_artifacts.RUNTIME_ROOT", root),
                patch("agent.run_artifacts.RUNS_DIR", root / "runs"),
            ):
                artifact = save_run_artifact(
                    stage="runner",
                    result=result,
                    initial_url="https://fixture.example.test",
                    instruction="verify active page evidence",
                    llm_provider="test",
                    llm_model="test",
                )

            stored_result = json.loads(artifact.result_path.read_text(encoding="utf-8"))
            stored_evidence = json.loads(artifact.evidence_path.read_text(encoding="utf-8"))
            copied_names = {
                Path(item["stored_as"]).name
                for item in stored_evidence["copied_files"]
            }
            self.assertIn("active-page-context.json", copied_names)
            self.assertIn("active-page-snapshot.txt", copied_names)
            self.assertTrue(Path(stored_result["page_snapshot_paths"][0]).is_file())
            self.assertTrue(Path(stored_result["active_page_contexts"][0]["context_path"]).is_file())

    def test_runner_preserves_helper_candidate_information(self) -> None:
        code = """import { test } from '@playwright/test';
import { expandSidebarGroup } from '../helpers';
test('ambiguous order menu', async ({ page }) => {
  await page.setContent(`
    <aside>
      <button role="menuitem">订单</button>
      <button role="menuitem">订单</button>
    </aside>
  `);
  await expandSidebarGroup(page, {
    name: '订单',
    preferredRole: 'menuitem',
    exact: true,
    scope: 'sidebar',
    timeout: 300,
  });
});
"""
        with TemporaryDirectory() as temporary_root:
            runtime_root = Path(temporary_root)
            with (
                patch("agent.runner.GENERATED_TEST_DIR", runtime_root / "tests" / "generated"),
                patch("agent.runner.RUNTIME_HELPERS_DIR", runtime_root / "tests" / "helpers"),
                patch("agent.runner.TEST_RESULTS_DIR", runtime_root / "test-results"),
            ):
                result = run_playwright_runner(
                    generated_code=code,
                    initial_url=None,
                    case_id="p0-ambiguous-diagnostic",
                    instruction="两个可见订单候选必须返回歧义",
                )
        self.assertFalse(result.success)
        self.assertTrue(result.failure_diagnostics)
        diagnostic = result.failure_diagnostics[0]
        self.assertEqual(diagnostic.failure_type, "LOCATOR_AMBIGUOUS")
        self.assertEqual(diagnostic.candidate_count, 2)
        self.assertEqual(len(diagnostic.candidates), 2)
        self.assertIn("候选元素", result.report_markdown)


class RunnerPrintPolicyTest(unittest.TestCase):
    def test_effective_print_mode_is_passed_to_playwright_child(self) -> None:
        generated_code = """import { test } from '@playwright/test';
test('print policy', async ({ page }) => {
  await page.setContent('<button>出票并打印</button>');
});
"""
        captured_env: dict[str, str] = {}

        def fake_run(
            command: list[str],
            *,
            cwd: Path,
            env: dict[str, str],
            timeout: float,
            cancel_event: object,
        ) -> subprocess.CompletedProcess[str]:
            captured_env.update(env)
            return subprocess.CompletedProcess(
                command,
                0,
                stdout='[AGENT_PRINT_INTERCEPT] {"reason":"window.print was intercepted"}\n1 passed',
                stderr="",
            )

        with TemporaryDirectory() as temporary_root:
            root = Path(temporary_root)
            with (
                patch.dict(os.environ, {"RUNNER_PRINT_MODE": "intercept"}, clear=False),
                patch("agent.runner.GENERATED_TEST_DIR", root / "tests" / "generated"),
                patch("agent.runner.RUNTIME_HELPERS_DIR", root / "tests" / "helpers"),
                patch("agent.runner.TEST_RESULTS_DIR", root / "test-results"),
                patch("agent.runner.resolve_npx_command", return_value="npx"),
                patch("agent.runner._playwright_dependency_error", return_value=None),
                patch("agent.runner._validate_generated_code", return_value=None),
                patch("agent.runner._run_cancellable_subprocess", side_effect=fake_run),
            ):
                result = run_playwright_runner(
                    generated_code=generated_code,
                    initial_url="https://fixture.example.test",
                    case_id="print-policy",
                    instruction="verify print handling",
                )

        self.assertTrue(result.success)
        self.assertEqual("intercept", captured_env.get("RUNNER_PRINT_MODE"))
        self.assertTrue(any("effective print mode passed to Playwright: intercept" in step for step in result.steps))
        self.assertTrue(any("Runner print interception evidence" in step for step in result.steps))


class HealerLayeredRepairTest(unittest.TestCase):
    @staticmethod
    def _failure_context(payload: dict[str, object]) -> str:
        return STRUCTURED_FAILURE_PREFIX + json.dumps(payload, ensure_ascii=False)

    def test_hidden_sidebar_failure_repairs_dsl_parameters_first(self) -> None:
        plan = ActionPlan(
            steps=[
                ExpandSidebarGroup(
                    action="expand_sidebar_group",
                    text="订单",
                    preferredRole="treeitem",
                    exact=False,
                    scope="page",
                )
            ]
        )
        repaired, strategy, changes = repair_action_plan_from_failure(
            plan,
            self._failure_context(
                {
                    "failure_type": "LOCATOR_HIDDEN",
                    "failure_stage": "expand_sidebar_group",
                    "message": "hidden order management",
                }
            ),
        )
        step = repaired.steps[0]
        self.assertEqual(strategy.layers[0], "dsl_parameters")
        self.assertEqual(step.preferred_role, "menuitem")
        self.assertTrue(step.exact)
        self.assertEqual(step.scope, "sidebar")
        self.assertTrue(changes)

    def test_view_detail_alias_repairs_helper_parameters(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowText="ORDER-1",
                    actionText="查看",
                )
            ]
        )
        repaired, _, _ = repair_action_plan_from_failure(
            plan,
            self._failure_context(
                {
                    "failure_type": "TEXT_ALIAS_MISMATCH",
                    "failure_stage": "click_table_row_action_button",
                    "message": "page uses 详情",
                    "semantic_target": {"semantic_action": "view-detail"},
                }
            ),
        )
        step = repaired.steps[0]
        self.assertEqual(step.action_semantic, "view-detail")
        self.assertIn("详情", step.accepted_action_names)

    def test_missing_context_never_invents_order_number(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickTableRowAction(
                    action="click_table_row_action",
                    serial="6",
                    actionText="查看",
                )
            ]
        )
        context = self._failure_context(
            {
                "failure_type": "BUSINESS_CONTEXT_MISSING",
                "failure_stage": "read_run_context",
                "message": "createdOrderNumber missing",
                "run_context": {"createdOrderNumber": None},
            }
        )
        repaired, strategy, changes = repair_action_plan_from_failure(plan, context)
        self.assertEqual(action_plan_to_json(repaired), action_plan_to_json(plan))
        self.assertEqual(changes, [])
        self.assertIn("Do not invent", " ".join(strategy.instructions))

    def test_failed_orphaned_capture_is_removed_by_healer(self) -> None:
        plan = ActionPlan(
            steps=[
                CaptureOrderNumber(action="capture_order_number", label="订单号"),
                ExpectPageOrPanelContains(action="expect_page_or_panel_contains", texts=["现场售票"]),
            ]
        )
        context = self._failure_context(
            {
                "failure_type": "BUSINESS_CONTEXT_MISSING",
                "failure_stage": "capture_order_number",
                "message": 'Could not capture an order number next to "订单号".',
                "run_context": {"createdOrderNumber": None},
            }
        )

        repaired, _, changes = repair_action_plan_from_failure(plan, context)

        self.assertEqual([step.action for step in repaired.steps], ["expect_page_or_panel_contains"])
        self.assertTrue(changes)

    def test_table_not_found_uses_existing_context_key_not_literal(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickTableRowAction(
                    action="click_table_row_action",
                    serial="6",
                    actionText="查看",
                )
            ]
        )
        repaired, _, changes = repair_action_plan_from_failure(
            plan,
            self._failure_context(
                {
                    "failure_type": "TABLE_ROW_NOT_FOUND",
                    "failure_stage": "click_table_row_action_row",
                    "message": "fixed row changed",
                    "run_context": {"createdOrderNumber": "ORDER-X"},
                }
            ),
        )
        step = repaired.steps[0]
        self.assertIsInstance(step.row_match, BusinessKeyRowMatch)
        self.assertEqual(step.row_match.column, "订单号")
        self.assertEqual(step.row_match.operator, "equals")
        self.assertEqual(step.row_match.value_from_context, "createdOrderNumber")
        self.assertIsNone(step.row_text_from_context)
        self.assertIsNone(step.serial)
        self.assertNotIn("ORDER-X", action_plan_to_json(repaired))
        self.assertTrue(changes)

    def test_missing_table_column_strategy_forbids_whole_row_fallback(self) -> None:
        strategy = select_repair_strategy(
            self._failure_context(
                {
                    "failure_type": "TABLE_COLUMN_NOT_FOUND",
                    "failure_stage": "click_table_row_action_column",
                    "message": "目标列不存在",
                    "original_strategy": {
                        "columns": ["订单编号"],
                        "conditions": [{"column": "订单编号", "operator": "equals", "value": "ORDER-X"}],
                    },
                }
            )
        )
        self.assertIn("visible table headers", " ".join(strategy.instructions))
        self.assertIn("do not fall back to whole-row contains", " ".join(strategy.instructions))

    def test_strategy_order_is_dsl_then_helper_then_ts(self) -> None:
        strategy = select_repair_strategy(
            self._failure_context(
                {
                    "failure_type": "LOCATOR_AMBIGUOUS",
                    "failure_stage": "click_text_and_maybe_switch_page",
                    "message": "two candidates",
                }
            )
        )
        self.assertEqual(
            strategy.layers[:4],
            ("dsl_parameters", "helper_parameters", "verified_alias_or_capability", "local_typescript"),
        )


if __name__ == "__main__":
    unittest.main()
