from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.action_schema import action_plan_to_json, parse_action_plan_json
from agent.cases import save_case, save_verified_case_version
from agent.healer import finalize_healer_result
from agent.healer_strategy import repair_action_plan_with_patches
from agent.healing import (
    build_immutable_expectation_manifest,
    build_healing_input,
    classify_healing_outcome,
    extract_immutable_expectations,
    healing_patch_fingerprint,
    validate_immutable_expectations,
    validate_immutable_manifest,
)
from agent.generator import _preserve_manifest_visible_assertions
from agent.runner_diagnostics import STRUCTURED_FAILURE_PREFIX
from agent.schemas import (
    DslPatch,
    HealerRunResult,
    NetworkEvidence,
    RepairAttempt,
    RunnerFailureDiagnostic,
    RunnerResult,
    TestTask,
)
from agent.service import _INTERNAL_AUTOMATION_MESSAGE, _sanitize_healing_mapping


def _dsl(*steps: dict[str, object]) -> str:
    return json.dumps({"steps": list(steps), "notes": []}, ensure_ascii=False)


def _code(*lines: str) -> str:
    body = "\n".join(f"  {line}" for line in lines)
    return (
        "import { test, expect } from '@playwright/test';\n"
        "import { clickTableRowAction, expectPageOrPanelContains } from '../helpers';\n"
        "test('p0-final', async ({ page }) => {\n"
        f"{body}\n"
        "});\n"
    )


class P0FinalHealingTest(unittest.TestCase):
    def test_negative_visibility_is_not_frozen_as_positive_manifest_value(self) -> None:
        requirement = "预期：表格区域仍可见，且未出现阻断性错误。"

        manifest = build_immutable_expectation_manifest(requirement=requirement)
        negative = [
            item for item in manifest.required_assertions if item.kind == "negative-visibility"
        ]

        self.assertEqual(1, len(negative))
        self.assertIn("阻断性错误", negative[0].protected_values)
        self.assertNotIn("阻断性错误", manifest.protected_values)

    def test_generator_replaces_inverted_positive_assertion_with_negative_oracle(self) -> None:
        task = TestTask(
            instruction="预期：表格区域仍可见，且未出现阻断性错误。",
            initial_url="https://example.test",
            llm_provider="fake",
            llm_model="fake",
        )
        plan = parse_action_plan_json(
            _dsl({"action": "expect_text_visible", "text": "阻断性错误"})
        )

        normalized = _preserve_manifest_visible_assertions(task, plan)
        serialized = action_plan_to_json(normalized)

        self.assertNotIn('"action": "expect_text_visible"', serialized)
        self.assertIn('"action": "expect_text_not_visible"', serialized)
        self.assertIn("阻断性错误", serialized)

    def test_negative_manifest_requires_negative_oracle_end_to_end(self) -> None:
        requirement = '预期：页面仍可见“用户审核列表”，且未出现“阻断性错误”。'
        manifest = build_immutable_expectation_manifest(requirement=requirement)
        valid_dsl = _dsl(
            {"action": "expect_text_visible", "text": "用户审核列表"},
            {"action": "expect_text_not_visible", "texts": ["阻断性错误"]},
        )

        self.assertIsNone(
            validate_immutable_manifest(
                manifest,
                requirement=requirement,
                candidate_dsl=valid_dsl,
                candidate_code=_code(
                    "await expectPageOrPanelContains(page, '用户审核列表');",
                    "await expectPageOrPanelNotContains(page, ['阻断性错误']);",
                ),
            )
        )
        inverted_error = validate_immutable_manifest(
            manifest,
            requirement=requirement,
            candidate_dsl=_dsl(
                {"action": "expect_text_visible", "text": "用户审核列表"},
                {"action": "expect_text_visible", "text": "阻断性错误"},
            ),
            candidate_code=_code(
                "await expectPageOrPanelContains(page, ['用户审核列表', '阻断性错误']);"
            ),
        )
        self.assertIn("Immutable negative expectation", inverted_error or "")

    def test_deictic_page_destination_is_not_a_protected_literal(self) -> None:
        manifest = build_immutable_expectation_manifest(
            requirement="验证列表可跳转到已展示的页码。"
        )

        self.assertNotIn("已展示的页码", manifest.protected_values)

    def test_relative_pagination_states_are_not_visible_literals_or_detail_return(self) -> None:
        requirement = (
            "预期：可见“下一页”。\n"
            "预期：列表分页切换到后续页，页面仍保持在“用户审核列表”，并可见“上一页”。\n"
            "预期：列表分页返回前一页，页面仍保持在“用户审核列表”，表格区域可继续使用。"
        )

        manifest = build_immutable_expectation_manifest(requirement=requirement)

        self.assertIn("下一页", manifest.protected_values)
        self.assertIn("上一页", manifest.protected_values)
        self.assertIn("用户审核列表", manifest.protected_values)
        self.assertNotIn("后续页", manifest.protected_values)
        self.assertNotIn("前一页", manifest.protected_values)
        self.assertNotIn("return_from_detail", manifest.required_actions)

    def test_mixed_positive_and_negative_literals_keep_independent_polarity(self) -> None:
        manifest = build_immutable_expectation_manifest(
            requirement='预期：页面仍可见“用户审核列表”，且未出现“阻断性错误”。'
        )
        positive = {
            value
            for item in manifest.required_assertions
            if item.kind == "business"
            for value in item.protected_values
        }
        negative = {
            value
            for item in manifest.required_assertions
            if item.kind == "negative-visibility"
            for value in item.protected_values
        }

        self.assertIn("用户审核列表", positive)
        self.assertNotIn("阻断性错误", positive)
        self.assertIn("阻断性错误", negative)
        self.assertIn("用户审核列表", manifest.protected_values)
        self.assertNotIn("阻断性错误", manifest.protected_values)

    def test_procedural_navigation_text_is_not_frozen_as_a_page_assertion(self) -> None:
        requirement = (
            "来源步骤与预期：\n"
            "2. 步骤：点击展开后的显示的“投诉建议”\n"
            "   预期：进入“投诉建议”页面"
        )

        expectations = extract_immutable_expectations(requirement, "", "")
        protected_values = [value for item in expectations for value in item.protected_values]

        self.assertNotIn("的“投诉建议", protected_values)
        self.assertIn("投诉建议", protected_values)
        self.assertNotIn(
            "2. 步骤：点击展开后的显示的“投诉建议”",
            [item.text for item in expectations],
        )

    def test_conditional_diagnostic_guidance_is_not_frozen_as_business_assertion(self) -> None:
        requirement = (
            "\u5982\u8bb0\u5f55\u6743\u9650\u6216\u6570\u636e\u72b6\u6001\u4e0d\u540c\u5bfc\u81f4\u4e0d\u53ef\u70b9\u51fb\uff0c"
            "\u5e94\u8bb0\u5f55\u4e3a\u6570\u636e\u6761\u4ef6\u5dee\u5f02\u3002\n"
            "\u9884\u671f\uff1a\u8868\u683c\u64cd\u4f5c\u5217\u663e\u793a\u67e5\u770b\u5165\u53e3"
        )

        expectations = extract_immutable_expectations(requirement, "", "")
        protected_values = [value for item in expectations for value in item.protected_values]
        manifest = build_immutable_expectation_manifest(requirement=requirement)

        self.assertNotIn("\u6570\u636e\u6761\u4ef6\u5dee\u5f02", protected_values)
        self.assertNotIn("\u6570\u636e\u6761\u4ef6\u5dee\u5f02", manifest.protected_values)
        self.assertIn("\u67e5\u770b\u5165\u53e3", protected_values)

    def test_postcondition_repair_accepts_only_observed_later_requested_target_as_alternative(self) -> None:
        action_dsl = _dsl(
            {"action": "expect_text_visible", "text": "门户选择"},
            {"action": "click_text", "text": "政务门户"},
            {"action": "expect_page_or_panel_contains", "texts": ["政务门户"]},
        )
        code = _code(
            "await expectPageOrPanelContains(page, ['门户选择']);",
            "await clickTextAndMaybeSwitchPage(page, '政务门户');",
            "await expectPageOrPanelContains(page, ['政务门户']);",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot_path = Path(temp_dir) / "active-page-snapshot.txt"
            snapshot_path.write_text(
                '- heading "工作台" [ref=e20]\n- button "政务门户" [ref=e401]',
                encoding="utf-8",
            )
            diagnostic = RunnerFailureDiagnostic(
                failure_type="POSTCONDITION_FAILED",
                failure_stage="expectPageOrPanelContains",
                message="Expected page to contain 门户选择",
                current_url="https://example.test/#/workbench/index",
                page_title="工作台",
                page_snapshot_path=str(snapshot_path),
                code_location="generated.spec.ts:4:1",
            )
            healing_input = build_healing_input(
                requirement="进入政务门户并验证工作台",
                planner_markdown="# plan",
                action_dsl=action_dsl,
                playwright_code=code,
                runner=RunnerResult(
                    success=False,
                    failure_diagnostics=[diagnostic],
                    active_page_contexts=[
                        {
                            "current_url": diagnostic.current_url,
                            "page_title": diagnostic.page_title,
                            "page_snapshot_path": str(snapshot_path),
                            "page_index": 0,
                            "page_count": 1,
                            "is_active": True,
                        }
                    ],
                ),
            )

        self.assertEqual(0, healing_input.planner_context.failed_step_index)
        repaired, strategy, changes, patches = repair_action_plan_with_patches(
            parse_action_plan_json(action_dsl),
            'AGENT_RUNNER_DIAGNOSTIC:{"failure_type":"POSTCONDITION_FAILED"}',
            failure_fingerprint=healing_input.failure.fingerprint,
            action_index=0,
            healing_input=healing_input,
        )

        self.assertEqual("POSTCONDITION_FAILED", strategy.failure_type)
        self.assertEqual("expect_any_text_visible", repaired.steps[0].action)
        self.assertEqual(["门户选择", "政务门户"], repaired.steps[0].texts)
        self.assertEqual("expect_page_or_panel_contains", repaired.steps[2].action)
        self.assertTrue(changes)
        self.assertEqual(1, len(patches))

    def test_postcondition_repair_does_not_invent_target_from_unrelated_active_page(self) -> None:
        action_dsl = _dsl(
            {"action": "expect_text_visible", "text": "办酒场所"},
            {"action": "expect_page_or_panel_contains", "texts": ["办酒场所列表"]},
        )
        code = _code(
            "await expectPageOrPanelContains(page, ['办酒场所']);",
            "await expectPageOrPanelContains(page, ['办酒场所列表']);",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot_path = Path(temp_dir) / "active-page-snapshot.txt"
            snapshot_path.write_text(
                '- heading "工作台" [ref=e20]\n- generic [ref=e21]: 请前往办酒场所列表查看待办消息',
                encoding="utf-8",
            )
            diagnostic = RunnerFailureDiagnostic(
                failure_type="POSTCONDITION_FAILED",
                failure_stage="expectPageOrPanelContains",
                message="Expected page to contain 办酒场所",
                current_url="https://example.test/#/workbench/index",
                page_title="工作台",
                page_snapshot_path=str(snapshot_path),
                code_location="generated.spec.ts:4:1",
            )
            healing_input = build_healing_input(
                requirement="查看办酒场所",
                planner_markdown="# plan",
                action_dsl=action_dsl,
                playwright_code=code,
                runner=RunnerResult(
                    success=False,
                    failure_diagnostics=[diagnostic],
                    active_page_contexts=[
                        {
                            "current_url": diagnostic.current_url,
                            "page_title": diagnostic.page_title,
                            "page_snapshot_path": str(snapshot_path),
                            "is_active": True,
                        }
                    ],
                ),
            )

        repaired, _, changes, patches = repair_action_plan_with_patches(
            parse_action_plan_json(action_dsl),
            'AGENT_RUNNER_DIAGNOSTIC:{"failure_type":"POSTCONDITION_FAILED"}',
            action_index=0,
            healing_input=healing_input,
        )

        self.assertEqual("expect_text_visible", repaired.steps[0].action)
        self.assertEqual([], changes)
        self.assertEqual([], patches)

    def test_locator_repair_switches_wrong_sidebar_scope_only_for_unique_clickable_page_entry(self) -> None:
        action_dsl = _dsl(
            {"action": "click_sidebar_item", "text": "现场巡查"},
            {"action": "expect_page_or_panel_contains", "texts": ["现场巡查", "序号", "查看详情"]},
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot_path = Path(temp_dir) / "active-page-snapshot.txt"
            snapshot_path.write_text(
                '- heading "快捷功能入口" [ref=e1]\n'
                '- generic [ref=e2] [cursor=pointer]: 现场巡查',
                encoding="utf-8",
            )
            diagnostic = RunnerFailureDiagnostic(
                failure_type="LOCATOR_NOT_FOUND",
                failure_stage="click_sidebar_item",
                message="No candidate matched the sidebar semantic target.",
                semantic_target={"type": "sidebar-item", "name": "现场巡查"},
                current_url="https://example.test/#/workbench/index",
                page_title="工作台",
                page_snapshot_path=str(snapshot_path),
            )
            healing_input = build_healing_input(
                requirement="进入现场巡查并查看详情",
                planner_markdown="# plan",
                action_dsl=action_dsl,
                playwright_code=_code("await clickSidebarItem(page, { name: '现场巡查' });"),
                runner=RunnerResult(
                    success=False,
                    failure_diagnostics=[diagnostic],
                    active_page_contexts=[
                        {
                            "current_url": diagnostic.current_url,
                            "page_title": diagnostic.page_title,
                            "page_snapshot_path": str(snapshot_path),
                            "is_active": True,
                        }
                    ],
                ),
            )

        repaired, _, changes, patches = repair_action_plan_with_patches(
            parse_action_plan_json(action_dsl),
            'AGENT_RUNNER_DIAGNOSTIC:{"failure_type":"LOCATOR_NOT_FOUND"}',
            action_index=0,
            healing_input=healing_input,
        )

        self.assertEqual("click_text", repaired.steps[0].action)
        self.assertEqual("现场巡查", repaired.steps[0].text)
        self.assertEqual("expect_page_or_panel_contains", repaired.steps[1].action)
        self.assertTrue(changes)
        self.assertEqual(1, len(patches))

    def test_execution_context_guard_maps_to_the_following_guarded_dsl_action(self) -> None:
        action_dsl = _dsl(
            {"action": "expect_page_or_panel_contains", "texts": ["统一订单"]},
            {
                "action": "click_table_row_action",
                "rowMatch": {
                    "type": "column-value",
                    "column": "序号",
                    "operator": "equals",
                    "value": "6",
                },
                "actionText": "详情",
            },
        )
        code = _code(
            "await expectPageOrPanelContains(activePage, ['统一订单']);",
            "activePage = await ensureExecutionContext(activePage, { action: 'table', tableHint: '统一订单' });",
            "await clickTableRowAction(activePage, { rowMatch: { type: 'column-value', column: '序号', operator: 'equals', value: '6' }, actionText: '详情' });",
        )
        diagnostic = RunnerFailureDiagnostic(
            failure_type="PRECONDITION_NOT_MET",
            failure_stage="execution_context_guard:table",
            message="table precondition was not ready on activePage",
            current_url="https://example.test/app/#/orders/unified",
            code_location="generated.spec.ts:5:1",
        )

        healing_input = build_healing_input(
            requirement="查看统一订单序号 6 的详情",
            planner_markdown="# plan",
            action_dsl=action_dsl,
            playwright_code=code,
            runner=RunnerResult(success=False, failure_diagnostics=[diagnostic]),
        )

        self.assertEqual(1, healing_input.planner_context.failed_step_index)
        self.assertEqual(
            "click_table_row_action",
            healing_input.generated_artifacts.failed_dsl_action["action"],
        )

    def test_healer_repairs_stale_search_label_from_unique_safe_active_page_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot = Path(temp_dir) / "active-search-snapshot.txt"
            snapshot.write_text(
                '- main\n'
                '  - textbox "用户名"\n'
                '  - textbox "密码"\n'
                '  - textbox "验证码"\n'
                '  - textbox "输入关键字进行搜索"\n'
                '  - button "搜索"\n',
                encoding="utf-8",
            )
            action_dsl = _dsl(
                {
                    "action": "search_and_select",
                    "label": "搜索",
                    "value": "目标应用",
                    "resultText": "目标应用",
                }
            )
            code = _code(
                "activePage = await ensureExecutionContext(activePage, { action: 'search', searchLabel: '搜索' });",
                "activePage = await searchAndSelectResult(activePage, { label: '搜索', value: '目标应用', resultText: '目标应用' });",
            )
            diagnostic = RunnerFailureDiagnostic(
                failure_type="PRECONDITION_NOT_MET",
                failure_stage="execution_context_guard:search",
                message="the requested search surface is not ready",
                current_url="https://example.test/#/workbench",
                code_location="generated.spec.ts:4:1",
                page_snapshot_path=str(snapshot),
            )
            runner = RunnerResult(
                success=False,
                failure_diagnostics=[diagnostic],
                active_page_contexts=[
                    {
                        "current_url": "https://example.test/#/login",
                        "page_title": "登录",
                        "page_index": 0,
                        "page_count": 2,
                    },
                    {
                        "current_url": "https://example.test/#/workbench",
                        "page_title": "工作台",
                        "page_index": 1,
                        "page_count": 2,
                        "is_active": True,
                        "page_snapshot_path": str(snapshot),
                    },
                ],
            )
            healing_input = build_healing_input(
                requirement="在工作台搜索并进入目标应用",
                planner_markdown="# plan",
                action_dsl=action_dsl,
                playwright_code=code,
                runner=runner,
            )

            repaired, _, changes, patches = repair_action_plan_with_patches(
                parse_action_plan_json(action_dsl),
                "Runner structured failure diagnostics:\n[" + diagnostic.model_dump_json() + "]",
                failure_fingerprint=healing_input.failure.fingerprint,
                action_index=healing_input.planner_context.failed_step_index,
                healing_input=healing_input,
            )
            payload = json.loads(action_plan_to_json(repaired))

            self.assertEqual("https://example.test/#/workbench", healing_input.active_page.url)
            self.assertEqual(0, healing_input.planner_context.failed_step_index)
            self.assertEqual("输入关键字进行搜索", payload["steps"][0]["label"])
            self.assertEqual("目标应用", payload["steps"][0]["value"])
            self.assertEqual("目标应用", payload["steps"][0]["resultText"])
            self.assertTrue(changes)
            self.assertEqual([0], [item.action_index for item in patches])

    def test_healer_absorbs_observed_character_spaced_action_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot = Path(temp_dir) / "active-table-snapshot.txt"
            snapshot.write_text(
                '- table\n'
                '  - row "7 测试场所 查 看"\n'
                '    - cell "7"\n'
                '    - cell "测试场所"\n'
                '    - cell "查 看"\n'
                '      - button "查 看"\n',
                encoding="utf-8",
            )
            action_dsl = _dsl(
                {
                    "action": "click_table_row_action",
                    "rowMatch": {
                        "type": "column-value",
                        "column": "序号",
                        "operator": "equals",
                        "value": "7",
                    },
                    "actionSemantic": "view-detail",
                    "acceptedActionNames": ["查看", "详情", "查看详情"],
                    "columnHint": "操作",
                }
            )
            diagnostic = RunnerFailureDiagnostic(
                failure_type="TEXT_ALIAS_MISMATCH",
                failure_stage="click_table_row_action_button",
                message="No visible button matched 查看",
                semantic_target={"semantic_action": "view-detail"},
                current_url="https://example.test/places",
                code_location="generated.spec.ts:4:1",
                page_snapshot_path=str(snapshot),
            )
            healing_input = build_healing_input(
                requirement="点击序号为 7 的记录右侧的查看",
                planner_markdown="# plan",
                action_dsl=action_dsl,
                playwright_code=_code(
                    "activePage = await clickTableRowAction(activePage, { actionSemantic: 'view-detail', acceptedActionNames: ['查看', '详情', '查看详情'] });"
                ),
                runner=RunnerResult(
                    success=False,
                    failure_diagnostics=[diagnostic],
                    active_page_contexts=[
                        {
                            "current_url": "https://example.test/places",
                            "page_title": "办酒场所",
                            "page_index": 0,
                            "page_count": 1,
                            "is_active": True,
                            "page_snapshot_path": str(snapshot),
                        }
                    ],
                ),
            )

            repaired, _, changes, patches = repair_action_plan_with_patches(
                parse_action_plan_json(action_dsl),
                "Runner structured failure diagnostics:\n[" + diagnostic.model_dump_json() + "]",
                failure_fingerprint=healing_input.failure.fingerprint,
                action_index=healing_input.planner_context.failed_step_index,
                healing_input=healing_input,
            )
            step = json.loads(action_plan_to_json(repaired))["steps"][0]

            self.assertIn("查 看", step["acceptedActionNames"])
            self.assertTrue(changes)
            self.assertEqual([0], [item.action_index for item in patches])

    def test_healing_input_uses_actual_active_page_and_maps_failed_action(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot = Path(temp_dir) / "active-page-snapshot.txt"
            snapshot.write_text(
                '- navigation "侧边栏"\n- table\n  - columnheader "序号"\n  - columnheader "订单号"\n',
                encoding="utf-8",
            )
            action_dsl = _dsl(
                {"action": "click_sidebar_item", "text": "统一订单"},
                {
                    "action": "click_table_row_action",
                    "serial": "6",
                    "actionText": "详情",
                },
            )
            code = _code(
                "await clickSidebarItem(page, { name: '统一订单' });",
                "await clickTableRowAction(page, { serial: '6', actionText: '详情' });",
            )
            diagnostic = RunnerFailureDiagnostic(
                failure_type="TABLE_ROW_NOT_FOUND",
                failure_stage="clickTableRowAction",
                message="target row was not found",
                current_url="https://example.test/orders",
                code_location="generated.spec.ts:5:9",
                page_snapshot_path=str(snapshot),
            )
            runner = RunnerResult(
                success=False,
                error="table failure",
                failure_diagnostics=[diagnostic],
                active_page_contexts=[
                    {
                        "current_url": "https://example.test/portal",
                        "page_index": 0,
                        "page_count": 2,
                    },
                    {
                        "current_url": "https://example.test/orders",
                        "page_title": "统一订单",
                        "page_index": 1,
                        "page_count": 2,
                        "is_active": True,
                        "page_snapshot_path": str(snapshot),
                    },
                ],
            )

            healing_input = build_healing_input(
                requirement="查看统一订单序号 6 的详情",
                planner_markdown="# plan",
                action_dsl=action_dsl,
                playwright_code=code,
                runner=runner,
            )

            self.assertEqual("https://example.test/orders", healing_input.active_page.url)
            self.assertEqual(1, healing_input.active_page.page_index)
            self.assertEqual(1, healing_input.planner_context.failed_step_index)
            self.assertEqual("click_table_row_action", healing_input.generated_artifacts.failed_dsl_action["action"])
            self.assertEqual({"序号": 0, "订单号": 1}, healing_input.reexploration.column_map)

    def test_serial_target_becomes_structured_row_match_on_only_failed_action(self) -> None:
        action_dsl = _dsl(
            {"action": "click_table_row_action", "serial": "5", "actionText": "详情"},
            {"action": "click_table_row_action", "serial": "6", "actionText": "详情"},
        )
        diagnostic = RunnerFailureDiagnostic(
            failure_type="LOCATOR_AMBIGUOUS",
            failure_stage="clickTableRowAction",
            message="fixed-column DOM clones produced ambiguous candidates",
            code_location="generated.spec.ts:5:1",
        )
        failure_context = STRUCTURED_FAILURE_PREFIX + diagnostic.model_dump_json()
        runner = RunnerResult(success=False, failure_diagnostics=[diagnostic])
        healing_input = build_healing_input(
            requirement="查看统一订单序号 6 的详情",
            planner_markdown="# plan",
            action_dsl=action_dsl,
            playwright_code=_code(
                "await clickTableRowAction(page, { serial: '5', actionText: '详情' });",
                "await clickTableRowAction(page, { serial: '6', actionText: '详情' });",
            ),
            runner=runner,
        )

        repaired, _, _, patches = repair_action_plan_with_patches(
            parse_action_plan_json(action_dsl),
            failure_context,
            failure_fingerprint=healing_input.failure.fingerprint,
            action_index=1,
            healing_input=healing_input,
        )
        payload = json.loads(action_plan_to_json(repaired))

        self.assertEqual("5", payload["steps"][0]["serial"])
        self.assertEqual(
            {"type": "column-value", "column": "序号", "operator": "equals", "value": "6"},
            payload["steps"][1]["rowMatch"],
        )
        self.assertEqual([1], [item.action_index for item in patches])

    def test_failed_expand_of_already_open_new_page_becomes_observed_url_postcondition(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot = Path(temp_dir) / "active-page-snapshot.txt"
            snapshot.write_text(
                '- main\n- heading "移风易俗长乐"\n- navigation\n  - menuitem "现场巡查"\n',
                encoding="utf-8",
            )
            action_dsl = _dsl(
                {
                    "action": "expand_sidebar_group",
                    "text": "移风易俗长乐",
                    "scope": "sidebar",
                    "expectedChild": "现场巡查",
                }
            )
            diagnostic = RunnerFailureDiagnostic(
                failure_type="LOCATOR_NOT_FOUND",
                failure_stage="expand_sidebar_group",
                message="No candidate matched the semantic target.",
                current_url="https://example.test/application/#/?appName=移风易俗长乐",
            )
            runner = RunnerResult(
                success=False,
                failure_diagnostics=[diagnostic],
                active_page_contexts=[
                    {
                        "current_url": "https://example.test/workbench",
                        "page_index": 0,
                        "page_count": 2,
                    },
                    {
                        "current_url": "https://example.test/application/#/change-habits/index/index",
                        "page_title": "移风易俗长乐 - 首页",
                        "page_index": 1,
                        "page_count": 2,
                        "is_active": True,
                        "page_snapshot_path": str(snapshot),
                    },
                ],
            )
            healing_input = build_healing_input(
                requirement="进入移风易俗长乐后查看现场巡查序号 10 的详情",
                planner_markdown="# plan",
                action_dsl=action_dsl,
                playwright_code=_code("await expandSidebarGroup(activePage, { name: '移风易俗长乐' });"),
                runner=runner,
            )

            repaired, strategy, changes, patches = repair_action_plan_with_patches(
                parse_action_plan_json(action_dsl),
                "Runner structured failure diagnostics:\n["
                + diagnostic.model_dump_json()
                + "]",
                failure_fingerprint=healing_input.failure.fingerprint,
                action_index=healing_input.planner_context.failed_step_index,
                healing_input=healing_input,
            )
            payload = json.loads(action_plan_to_json(repaired))

            self.assertEqual("expect_url_contains", payload["steps"][0]["action"])
            self.assertEqual("#/change-habits/index/index", payload["steps"][0]["text"])
            self.assertTrue(changes)
            self.assertEqual([0], [item.action_index for item in patches])

    def test_modal_only_detail_postcondition_becomes_shape_agnostic_on_observed_detail_route(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot = Path(temp_dir) / "detail-snapshot.txt"
            snapshot.write_text(
                '- navigation "breadcrumb"\n- main\n  - heading "详情"\n  - text "航空一般"\n',
                encoding="utf-8",
            )
            action_dsl = _dsl(
                {
                    "action": "click_table_row_action",
                    "rowMatch": {
                        "type": "column-value",
                        "column": "序号",
                        "operator": "equals",
                        "value": "10",
                    },
                    "actionText": "查看详情",
                },
                {"action": "expect_modal_open", "title": "查看详情"},
            )
            diagnostic = RunnerFailureDiagnostic(
                failure_type="POSTCONDITION_FAILED",
                failure_stage="expectModalOpen",
                message='Expected modal or drawer containing "查看详情" to be visible',
                current_url="https://example.test/application/#/change-habits/interview/detail?eventId=1",
                code_location="generated.spec.ts:6:9",
            )
            runner = RunnerResult(
                success=False,
                failure_diagnostics=[diagnostic],
                active_page_contexts=[
                    {
                        "current_url": "https://example.test/application/#/change-habits/interview/detail?eventId=1",
                        "page_title": "移风易俗长乐 - 详情",
                        "page_index": 1,
                        "page_count": 2,
                        "is_active": True,
                        "page_snapshot_path": str(snapshot),
                    }
                ],
            )
            code = _code(
                "await clickTableRowAction(activePage, { rowMatch: { type: 'column-value', column: '序号', operator: 'equals', value: '10' }, actionText: '查看详情' });",
                "await expectModalOpen(activePage, { title: '查看详情' });",
            )
            healing_input = build_healing_input(
                requirement="查看现场巡查序号 10（航空一般）的详情",
                planner_markdown="# plan",
                action_dsl=action_dsl,
                playwright_code=code,
                runner=runner,
            )

            repaired, strategy, changes, patches = repair_action_plan_with_patches(
                parse_action_plan_json(action_dsl),
                "Runner structured failure diagnostics:\n["
                + diagnostic.model_dump_json()
                + "]",
                failure_fingerprint=healing_input.failure.fingerprint,
                action_index=healing_input.planner_context.failed_step_index,
                healing_input=healing_input,
            )
            payload = json.loads(action_plan_to_json(repaired))

            self.assertEqual(1, healing_input.planner_context.failed_step_index)
            self.assertEqual("expect_page_or_panel_contains", payload["steps"][1]["action"])
            self.assertEqual(["\u79fb\u98ce\u6613\u4fd7\u957f\u4e50 - \u8be6\u60c5"], payload["steps"][1]["texts"])
            self.assertEqual("expect_url_contains", payload["steps"][2]["action"])
            self.assertEqual("POSTCONDITION_FAILED", strategy.failure_type)
            self.assertTrue(changes)
            self.assertEqual([1, 1], [item.action_index for item in patches])

    def test_planner_only_modal_shape_is_not_an_immutable_business_expectation(self) -> None:
        original_dsl = _dsl(
            {"action": "click_text", "text": "查看详情"},
            {"action": "expect_modal_open", "title": "查看详情"},
        )
        healing_input = build_healing_input(
            requirement="点击查看详情并检查详情内容是否正常出现",
            planner_markdown="8. 验证出现对应的‘查看详情’窗口/弹窗/抽屉。",
            action_dsl=original_dsl,
            playwright_code=_code("await expectModalOpen(activePage, { title: '查看详情' });"),
            runner=RunnerResult(success=False, error="modal shape mismatch"),
        )
        candidate_dsl = _dsl(
            {"action": "click_text", "text": "查看详情"},
            {"action": "expect_page_or_panel_contains", "texts": ["详情"]},
        )

        error = validate_immutable_expectations(
            healing_input,
            candidate_dsl=candidate_dsl,
            candidate_code=_code(
                "activePage = await clickTextAndMaybeSwitchPage(activePage, '查看详情');",
                "await expectPageOrPanelContains(activePage, ['详情']);",
            ),
        )

        self.assertIsNone(error)
        self.assertTrue(all(item.source != "planner" for item in healing_input.requirement.immutable_expectations))

    def test_output_contract_phrase_is_not_an_immutable_code_literal(self) -> None:
        action_dsl = _dsl({"action": "click_sidebar_item", "text": "投诉建议"})
        healing_input = build_healing_input(
            requirement=(
                "请为以下平台用例生成 Runner 可验证的、自包含 Playwright TypeScript 测试代码。\n"
                "预期：“投诉建议”模块展开。"
            ),
            planner_markdown="# plan",
            action_dsl=action_dsl,
            playwright_code=_code("await clickTextAndMaybeSwitchPage(page, '投诉建议');"),
            runner=RunnerResult(success=False, error="locator ambiguity"),
        )

        error = validate_immutable_expectations(
            healing_input,
            candidate_dsl=action_dsl,
            candidate_code=_code("await clickTextAndMaybeSwitchPage(page, '投诉建议');"),
        )

        self.assertIsNone(error)
        self.assertNotIn(
            "以下平台用例生成",
            [value for item in healing_input.requirement.immutable_expectations for value in item.protected_values],
        )

    def test_scoped_click_text_can_replace_table_view_strategy_without_removing_business_action(self) -> None:
        scope_text = "\u6d88\u606f\u5217\u8868"
        view_text = "\u67e5\u770b"
        original_dsl = _dsl(
            {
                "action": "click_table_row_action",
                "row": 1,
                "actionSemantic": "view-detail",
                "acceptedActionNames": ["\u67e5\u770b\u8be6\u60c5", view_text],
                "tableHint": scope_text,
                "postconditionTexts": ["\u6d88\u606f\u8be6\u60c5"],
            }
        )
        healing_input = build_healing_input(
            requirement="\u4ece\u6d88\u606f\u5217\u8868\u4e2d\u4efb\u610f\u9009\u62e9\u4e00\u6761\u6d88\u606f\u67e5\u770b\u8be6\u60c5\u3002",
            planner_markdown="# plan",
            action_dsl=original_dsl,
            playwright_code=_code(
                "await clickTableRowAction(activePage, { row: 1, actionSemantic: 'view-detail', tableHint: '\u6d88\u606f\u5217\u8868', postconditionTexts: ['\u6d88\u606f\u8be6\u60c5'] });"
            ),
            runner=RunnerResult(success=False, error="redundant detail-body assertion failed"),
        )
        candidate_dsl = _dsl(
            {
                "action": "click_text",
                "text": view_text,
                "scopeText": scope_text,
                "allowAny": True,
            }
        )

        error = validate_immutable_expectations(
            healing_input,
            candidate_dsl=candidate_dsl,
            candidate_code=_code(
                "activePage = await clickTextAndMaybeSwitchPage(activePage, '\u67e5\u770b', { scopeText: '\u6d88\u606f\u5217\u8868', allowAny: true });"
            ),
        )

        self.assertTrue(any(item.source == "dsl" for item in healing_input.requirement.immutable_expectations))
        self.assertIsNone(error)

    def test_removing_view_details_business_action_is_still_rejected(self) -> None:
        original_dsl = _dsl(
            {
                "action": "click_table_row_action",
                "row": 1,
                "actionSemantic": "view-detail",
                "actionText": "\u67e5\u770b",
                "tableHint": "\u6d88\u606f\u5217\u8868",
                "postconditionTexts": ["\u6d88\u606f\u8be6\u60c5"],
            }
        )
        healing_input = build_healing_input(
            requirement="\u4ece\u6d88\u606f\u5217\u8868\u4e2d\u4efb\u610f\u9009\u62e9\u4e00\u6761\u6d88\u606f\u67e5\u770b\u8be6\u60c5\u3002",
            planner_markdown="# plan",
            action_dsl=original_dsl,
            playwright_code=_code(
                "await clickTableRowAction(activePage, { row: 1, actionSemantic: 'view-detail', actionText: '\u67e5\u770b' });"
            ),
            runner=RunnerResult(success=False, error="redundant detail-body assertion failed"),
        )

        error = validate_immutable_expectations(
            healing_input,
            candidate_dsl=_dsl({"action": "expect_page_interactive"}),
            candidate_code=_code("await page.waitForFunction(() => document.readyState === 'complete');"),
        )

        self.assertIsNotNone(error)
        self.assertTrue(
            "Immutable DSL expectation was removed or changed" in (error or "")
            or "Explicit business target/action was removed or replaced" in (error or "")
            or "Immutable manifest target/action was removed or replaced" in (error or "")
        )

    def test_question_form_visibility_is_not_locked_as_a_literal_value(self) -> None:
        cases = [
            (
                "在政务门户消息详情页检查信息主题、发件人、发送时间和消息内容是否完整展示，确认消息详情只读查看可用",
                "否完整展示",
            ),
            (
                "在政务门户消息详情页检查正文阅读区域及字号、字体、行高相关显示控件是否可见，确认详情页阅读辅助区域正常加载",
                "控件是否可见",
            ),
        ]

        for requirement, false_literal in cases:
            with self.subTest(requirement=requirement):
                healing_input = build_healing_input(
                    requirement=requirement,
                    planner_markdown="# live planner observations",
                    action_dsl=_dsl(
                        {"action": "click_text", "text": "查看详情"},
                        {
                            "action": "expect_page_or_panel_contains",
                            "texts": ["信息主题:", "消息内容:", "默认字号"],
                        }
                    ),
                    playwright_code=_code(
                        "activePage = await clickTextAndMaybeSwitchPage(activePage, '查看详情');",
                        "await expectPageOrPanelContains(page, ['信息主题:', '消息内容:', '默认字号']);"
                    ),
                    runner=RunnerResult(success=False, error="locator mismatch"),
                )

                protected_values = {
                    value
                    for expectation in healing_input.requirement.immutable_expectations
                    for value in expectation.protected_values
                }
                self.assertNotIn(false_literal, protected_values)
                self.assertIsNone(
                    validate_immutable_expectations(
                        healing_input,
                        candidate_dsl=_dsl(
                            {"action": "click_text", "text": "查看详情"},
                            {
                                "action": "expect_page_or_panel_contains",
                                "texts": ["信息主题:", "消息内容:", "默认字号"],
                            }
                        ),
                        candidate_code=_code(
                            "activePage = await clickTextAndMaybeSwitchPage(activePage, '查看详情');",
                            "await expectPageOrPanelContains(page, ['信息主题:', '消息内容:', '默认字号']);"
                        ),
                    )
                )

    def test_planner_position_cannot_override_user_serial_identity(self) -> None:
        original_dsl = _dsl(
            {
                "action": "click_table_row_action",
                "rowMatch": {
                    "type": "column-value",
                    "column": "序号",
                    "operator": "equals",
                    "value": "6",
                },
                "actionText": "详情",
            }
        )
        healing_input = build_healing_input(
            requirement="查看统一订单序号为 6 的详情",
            planner_markdown="选择第 6 条记录并查看详情。",
            action_dsl=original_dsl,
            playwright_code=_code(
                "await clickTableRowAction(activePage, { rowMatch: { type: 'column-value', column: '序号', operator: 'equals', value: '6' }, actionText: '详情' });"
            ),
            runner=RunnerResult(success=False, error="login postcondition failed"),
        )

        error = validate_immutable_expectations(
            healing_input,
            candidate_dsl=original_dsl,
            candidate_code=_code(
                "await clickTableRowAction(activePage, { rowMatch: { type: 'column-value', column: '序号', operator: 'equals', value: '6' }, actionText: '详情' });"
            ),
        )

        self.assertIsNone(error)
        self.assertTrue(
            any(target.source == "planner" and target.target_type == "position" for target in healing_input.requirement.explicit_targets)
        )

    def test_immutable_expected_status_cannot_be_removed_or_changed(self) -> None:
        original_dsl = _dsl(
            {"action": "click_text", "text": "退票"},
            {
                "action": "expect_page_or_panel_contains",
                "texts": ["已退票"],
            }
        )
        healing_input = build_healing_input(
            requirement="退票后订单状态应为“已退票”",
            planner_markdown="# plan",
            action_dsl=original_dsl,
            playwright_code=_code("await expectPageOrPanelContains(page, ['已退票']);"),
            runner=RunnerResult(success=False, error="postcondition failed"),
        )
        changed_dsl = _dsl(
            {"action": "click_text", "text": "退票"},
            {
                "action": "expect_page_or_panel_contains",
                "texts": ["待使用"],
            }
        )

        error = validate_immutable_expectations(
            healing_input,
            candidate_dsl=changed_dsl,
            candidate_code=_code(
                "await clickTextAndMaybeSwitchPage(page, '退票');",
                "await expectPageOrPanelContains(page, ['待使用']);",
            ),
        )
        self.assertIn("已退票", error or "")

    def test_equivalent_structured_patch_is_rejected_before_runner(self) -> None:
        action_dsl = _dsl({"action": "click_sidebar_item", "text": "订单管理"})
        runner = RunnerResult(
            success=False,
            failure_diagnostics=[
                RunnerFailureDiagnostic(
                    failure_type="LOCATOR_AMBIGUOUS",
                    failure_stage="clickSidebarItem",
                    message="ambiguous",
                    code_location="generated.spec.ts:4:1",
                )
            ],
        )
        healing_input = build_healing_input(
            requirement="进入订单管理",
            planner_markdown="# plan",
            action_dsl=action_dsl,
            playwright_code=_code("await clickSidebarItem(page, { name: '订单管理' });"),
            runner=runner,
        )
        candidate_dsl = _dsl(
            {
                "action": "click_sidebar_item",
                "text": "订单管理",
                "scope": "sidebar",
                "preferredRole": "menuitem",
                "exact": True,
            }
        )
        structured_patch = DslPatch(
            failureFingerprint=healing_input.failure.fingerprint,
            actionIndex=0,
            changes={"scope": "sidebar", "preferredRole": "menuitem", "exact": True},
            reason="scope the target",
            expectedEffect="one menu item",
        )
        patch_fingerprint = healing_patch_fingerprint([structured_patch])
        healing_input = healing_input.model_copy(
            update={
                "repair_history": [
                    RepairAttempt(
                        attempt=1,
                        failureFingerprint=healing_input.failure.fingerprint,
                        strategy="dsl_parameters",
                        patches=[structured_patch],
                        patchFingerprint=patch_fingerprint,
                        runnerSuccess=False,
                    )
                ]
            }
        )
        result = finalize_healer_result(
            HealerRunResult(
                success=True,
                healed_code=_code("await clickSidebarItem(page, { name: '订单管理', scope: 'sidebar' });"),
                healed_action_dsl=candidate_dsl,
                patches=[structured_patch],
            ),
            healing_input=healing_input,
            original_action_dsl=action_dsl,
            original_code=_code("await clickSidebarItem(page, { name: '订单管理' });"),
        )

        self.assertFalse(result.success)
        self.assertIn("Equivalent", result.error or "")

    def test_whole_spec_regeneration_is_allowed_when_business_expectations_are_preserved(self) -> None:
        action_dsl = _dsl({"action": "expect_page_or_panel_contains", "texts": ["搜索"]})
        original_code = _code(
            *[f"const originalValue{index} = {index};" for index in range(40)],
            "await expectPageOrPanelContains(page, ['搜索']);",
        )
        runner = RunnerResult(
            success=False,
            failure_diagnostics=[
                RunnerFailureDiagnostic(
                    failure_type="POSTCONDITION_FAILED",
                    failure_stage="expectPageOrPanelContains",
                    message="presentation spacing mismatch",
                    code_location="generated.spec.ts:4:1",
                )
            ],
        )
        healing_input = build_healing_input(
            requirement="检查搜索按钮可见",
            planner_markdown="# plan",
            action_dsl=action_dsl,
            playwright_code=original_code,
            runner=runner,
        )
        regenerated_code = _code(
            *[f"const regeneratedValue{index} = {index};" for index in range(40)],
            "await expectPageOrPanelContains(page, ['搜索']);",
        )

        result = finalize_healer_result(
            HealerRunResult(success=True, healed_code=regenerated_code, healed_action_dsl=action_dsl),
            healing_input=healing_input,
            original_action_dsl=action_dsl,
            original_code=original_code,
        )

        self.assertTrue(result.success)
        self.assertTrue(result.patches)
        self.assertGreater(result.patches[0].end_line - result.patches[0].start_line + 1, 30)

    def test_sut_defect_requires_successful_action_refresh_and_stable_business_key(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            snapshot = Path(temp_dir) / "snapshot.txt"
            snapshot.write_text('- main\n- text "订单号 ORDER-66001"\n- text "待使用"\n', encoding="utf-8")
            action_dsl = _dsl(
                {
                    "action": "click_table_row_action",
                    "rowMatch": {
                        "type": "business-key",
                        "column": "订单号",
                        "operator": "equals",
                        "value": "ORDER-66001",
                    },
                    "actionText": "退票",
                },
                {"action": "expect_page_or_panel_contains", "texts": ["已退票"]},
            )
            diagnostic = RunnerFailureDiagnostic(
                failure_type="POSTCONDITION_FAILED",
                failure_stage="expectPageOrPanelContains",
                message="expected 已退票, actual 待使用",
                current_url="https://example.test/orders",
                code_location="generated.spec.ts:5:1",
                page_snapshot_path=str(snapshot),
            )
            runner = RunnerResult(success=False, summary="business postcondition failed", failure_diagnostics=[diagnostic])
            healing_input = build_healing_input(
                requirement="退票订单号 ORDER-66001 后状态应为“已退票”",
                planner_markdown="# plan",
                action_dsl=action_dsl,
                playwright_code=_code(
                    "await clickTableRowAction(page, { rowMatch: { type: 'business-key', column: '订单号', operator: 'equals', value: 'ORDER-66001' }, actionText: '退票' });",
                    "await expectPageOrPanelContains(page, ['已退票']);",
                ),
                runner=runner.model_copy(
                    update={
                        "active_page_contexts": [
                            {
                                "current_url": "https://example.test/orders",
                                "page_index": 0,
                                "page_count": 1,
                                "is_active": True,
                                "page_snapshot_path": str(snapshot),
                            }
                        ]
                    }
                ),
            )
            runtime = healing_input.runtime_evidence.model_copy(
                update={
                    "network_requests": [
                        NetworkEvidence(
                            method="POST",
                            url="https://example.test/api/orders/ORDER-66001/refund",
                            status=200,
                            requestTime="2026-07-22T10:00:00.000Z",
                        ),
                        NetworkEvidence(
                            method="GET",
                            url="https://example.test/api/orders/ORDER-66001",
                            status=200,
                            requestTime="2026-07-22T10:00:01.000Z",
                        ),
                    ]
                }
            )
            healing_input = healing_input.model_copy(update={"runtime_evidence": runtime})
            history = [
                RepairAttempt(
                    attempt=1,
                    failureFingerprint=healing_input.failure.fingerprint,
                    strategy="dsl_parameters",
                    runnerSuccess=False,
                    resultFingerprint=healing_input.failure.fingerprint,
                    targetReverified=True,
                    stateChangeConfirmed=True,
                    refreshConfirmed=True,
                )
            ]

            outcome = classify_healing_outcome(
                runner=runner,
                healing_input=healing_input,
                repair_history=history,
                generated_code=_code("await expectPageOrPanelContains(page, ['已退票']);"),
                action_dsl=action_dsl,
            )
            self.assertEqual("SUT_DEFECT", outcome.status)
            self.assertIn("ORDER-66001", outcome.business_object_id)

            no_refresh_input = healing_input.model_copy(
                update={
                    "runtime_evidence": runtime.model_copy(
                        update={"network_requests": runtime.network_requests[:1]}
                    )
                }
            )
            no_refresh = classify_healing_outcome(
                runner=runner,
                healing_input=no_refresh_input,
                repair_history=history,
                generated_code="code",
                action_dsl=action_dsl,
            )
            self.assertEqual("INTERNAL_AUTOMATION_FAILURE", no_refresh.status)

    def test_public_view_hides_locator_and_patch_details(self) -> None:
        payload = {
            "success": False,
            "summary": "strict mode violation: locator resolved to 3 elements",
            "failure_reason": "Locator getByText('统一订单') is ambiguous",
            "runner_summary": "Playwright strict mode violation",
            "repair_history": [{"patches": [{"repairType": "dsl_patch"}]}],
            "healing_input": {"failure": {"candidates": [1, 2, 3]}},
            "triage": {"category": "helper_gap"},
            "healing_outcome": {
                "status": "INTERNAL_AUTOMATION_FAILURE",
                "summary": "internal",
                "maintenanceMessage": "strict mode violation",
            },
            "terminal_status": "INTERNAL_AUTOMATION_FAILURE",
        }

        public = _sanitize_healing_mapping(payload)
        serialized = json.dumps(public, ensure_ascii=False).lower()
        self.assertNotIn("locator", serialized)
        self.assertNotIn("strict mode", serialized)
        self.assertNotIn("candidates", serialized)
        self.assertTrue(public["summary"].startswith(_INTERNAL_AUTOMATION_MESSAGE))
        self.assertIn("解决建议：", public["summary"])

    def test_human_blockers_return_exact_reason_and_required_action(self) -> None:
        cases = (
            ("页面要求短信验证码或 MFA", "CAPTCHA_OR_MFA"),
            ("account locked by administrator", "ACCOUNT_LOCKED"),
            ("invalid password for test account", "CREDENTIALS_INVALID"),
            ("permission denied with 403", "PERMISSION_DENIED"),
            ("environment unavailable: ECONNREFUSED", "ENVIRONMENT_UNAVAILABLE"),
        )
        for message, expected_reason in cases:
            with self.subTest(message=message):
                outcome = classify_healing_outcome(
                    runner=RunnerResult(success=False, summary=message),
                    healing_input=None,
                    repair_history=[],
                    generated_code="",
                    action_dsl="",
                )
                self.assertEqual("HUMAN_BLOCKED", outcome.status)
                self.assertEqual(expected_reason, outcome.reason)
                self.assertTrue(outcome.required_action)

    def test_structured_locator_failure_does_not_become_permission_blocker(self) -> None:
        outcome = classify_healing_outcome(
            runner=RunnerResult(
                success=False,
                summary="permission denied text appeared in the generated recovery context",
                failure_diagnostics=[
                    RunnerFailureDiagnostic(
                        failure_type="LOCATOR_AMBIGUOUS",
                        failure_stage="capture_order_number",
                        message="Multiple current-run identifiers were observed; refusing to guess.",
                    )
                ],
            ),
            healing_input=None,
            repair_history=[],
            generated_code="",
            action_dsl="",
        )

        self.assertEqual("INTERNAL_AUTOMATION_FAILURE", outcome.status)
        self.assertIsNone(outcome.reason)

    def test_visible_captcha_field_alone_is_not_a_human_blocker(self) -> None:
        outcome = classify_healing_outcome(
            runner=RunnerResult(
                success=False,
                summary="业务搜索框未找到",
                error_context_texts=[
                    '- textbox "用户名"\n- textbox "密码"\n- textbox "验证码"\n- button "登录"'
                ],
            ),
            healing_input=None,
            repair_history=[],
            generated_code="",
            action_dsl="",
        )

        self.assertEqual("INTERNAL_AUTOMATION_FAILURE", outcome.status)
        self.assertIsNone(outcome.reason)

    def test_verified_repair_does_not_create_agent_owned_case_version(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch("agent.cases.CASES_DIR", Path(temp_dir)):
            save_case(
                initial_url="https://example.test",
                instruction="查看订单",
                plan_markdown="# plan",
                generated_code=_code("await expect(page.locator('body')).toBeVisible();"),
                status="saved_verified",
            )
            version = save_verified_case_version(
                initial_url="https://example.test",
                instruction="查看订单",
                plan_markdown="# plan",
                action_dsl=_dsl({"action": "expect_page_interactive"}),
                generated_code=_code("await expect(page.locator('body')).toBeVisible();"),
                runner_run_dir="runs/runner-1",
                repair_history=[],
            )

            self.assertTrue(version["runner_verified"])
            self.assertEqual("platform-owned", version["storage"])
            self.assertEqual("", version["version_dir"])
            self.assertEqual([], list(Path(temp_dir).iterdir()))


if __name__ == "__main__":
    unittest.main()
