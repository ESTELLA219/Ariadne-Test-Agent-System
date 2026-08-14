from __future__ import annotations

import unittest

from agent.action_codegen import render_playwright_test
from agent.action_models import (
    ActionPlan,
    CaptureOrderNumber,
    ClickMenuItem,
    ClickSidebarItem,
    ClickTableRowAction,
    ClickText,
    ColumnValueRowMatch,
    ExpectAnyTextVisible,
    MultiColumnRowMatch,
    PositionRowMatch,
    SearchAndSelect,
    SelectOption,
)
from agent.runtime_capture_contract import (
    RUNTIME_CAPTURE_EVIDENCE_REF,
    RUNTIME_CAPTURE_SOURCE_REF,
    RUNTIME_CAPTURE_SOURCE_TYPE,
    ensure_runtime_capture_contract,
    runtime_capture_producer_index,
)
from agent.schemas import TestTask


class RuntimeCaptureContractTests(unittest.TestCase):
    def test_dynamic_create_consume_flow_is_bound_without_button_label_vocabulary(self) -> None:
        plan = ActionPlan(
            steps=[
                SearchAndSelect(
                    action="search_and_select",
                    label="资源入口",
                    value="业务系统",
                    resultText="业务系统",
                ),
                SelectOption(action="select_option", label="资源类型", option="新资源"),
                ClickMenuItem(action="click_menu_item", text="提交当前表单"),
                ExpectAnyTextVisible(action="expect_any_text_visible", texts=["操作完成"]),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch=ColumnValueRowMatch(
                        type="column-value", column="对象标识", operator="equals", value="新资源"
                    ),
                    actionSemantic="view-detail",
                ),
            ]
        )

        normalized, changed = ensure_runtime_capture_contract(
            "创建一个新资源后查看本次运行刚生成的同一条记录。",
            "# partial plan\nThe later row is the newly created object.",
            plan,
        )

        self.assertTrue(changed)
        self.assertEqual(
            [
                "search_and_select",
                "select_option",
                "click_menu_item",
                "capture_order_number",
                "expect_any_text_visible",
                "click_table_row_action",
            ],
            [step.action for step in normalized.steps],
        )
        capture = normalized.steps[3]
        self.assertIsInstance(capture, CaptureOrderNumber)
        self.assertEqual(RUNTIME_CAPTURE_SOURCE_TYPE, capture.source_type)
        self.assertEqual(RUNTIME_CAPTURE_SOURCE_REF, capture.source_ref)
        self.assertEqual(RUNTIME_CAPTURE_EVIDENCE_REF, capture.evidence_ref)
        consumer = normalized.steps[-1]
        self.assertIsInstance(consumer, ClickTableRowAction)
        self.assertEqual("createdOrderNumber", consumer.row_match.value_from_context)
        self.assertEqual("对象标识", consumer.row_match.column)

    def test_existing_fixed_serial_lookup_is_not_rewritten_as_current_run_creation(self) -> None:
        plan = ActionPlan(
            steps=[
                SearchAndSelect(
                    action="search_and_select", label="入口", value="订单查询", resultText="订单查询"
                ),
                ClickTableRowAction(
                    action="click_table_row_action",
                    row=6,
                    actionSemantic="view-detail",
                ),
            ]
        )

        normalized, changed = ensure_runtime_capture_contract(
            "查看已有记录的第 6 条详情。",
            "The requirement explicitly selects an existing fixed row.",
            plan,
        )

        self.assertFalse(changed)
        self.assertEqual(["search_and_select", "click_table_row_action"], [step.action for step in normalized.steps])
        self.assertIsNone(next((step for step in normalized.steps if isinstance(step, CaptureOrderNumber)), None))

    def test_fixed_identifier_column_after_sidebar_navigation_is_not_rewritten(self) -> None:
        """Planner boilerplate must not turn a literal 序号 lookup into a run dependency."""

        plan = ActionPlan(
            steps=[
                SearchAndSelect(
                    action="search_and_select", label="搜索", value="目标应用", resultText="目标应用"
                ),
                ClickSidebarItem(action="click_sidebar_item", text="目标列表"),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch=ColumnValueRowMatch(
                        type="column-value", column="序号", operator="equals", value="7"
                    ),
                    actionSemantic="view-detail",
                ),
            ]
        )

        normalized, changed = ensure_runtime_capture_contract(
            "查看本次运行上下文中的目标列表，对该记录点击查看。",
            "The plan verifies the current page and then opens the existing row.",
            plan,
        )

        self.assertFalse(changed)
        row = normalized.steps[-1]
        self.assertIsInstance(row, ClickTableRowAction)
        self.assertEqual("7", row.row_match.value)
        self.assertIsNone(row.row_match.value_from_context)
        self.assertIsNone(next((step for step in normalized.steps if isinstance(step, CaptureOrderNumber)), None))

    def test_existing_multi_column_row_with_fixed_identifier_is_not_rewritten(self) -> None:
        plan = ActionPlan(
            steps=[
                SearchAndSelect(
                    action="search_and_select",
                    label="Application search",
                    value="Business app",
                    resultText="Business app",
                ),
                ClickMenuItem(action="click_menu_item", text="Venue list"),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch=MultiColumnRowMatch(
                        type="multi-column",
                        conditions=[
                            ColumnValueRowMatch(
                                type="column-value",
                                column="Serial",
                                operator="equals",
                                value="7",
                                valueSource="planner-observed",
                                evidenceRef="fresh list snapshot, Serial column",
                            ),
                            ColumnValueRowMatch(
                                type="column-value",
                                column="Venue name",
                                operator="equals",
                                value="Test venue 2",
                            ),
                        ],
                    ),
                    actionSemantic="view-detail",
                ),
            ]
        )

        normalized, changed = ensure_runtime_capture_contract(
            "View the existing row whose serial is 7 and name is Test venue 2.",
            "The current Planner run observed this existing record on the list page.",
            plan,
        )

        self.assertFalse(changed)
        self.assertEqual(plan, normalized)
        self.assertFalse(any(isinstance(step, CaptureOrderNumber) for step in normalized.steps))

    def test_planner_observed_name_row_is_existing_data_not_current_run_output(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickMenuItem(action="click_menu_item", text="Open list"),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch=ColumnValueRowMatch(
                        type="column-value",
                        column="Venue name",
                        value="Test venue 2",
                        valueSource="planner-observed",
                        evidenceRef="fresh list snapshot, Venue name column",
                    ),
                    actionSemantic="view-detail",
                ),
            ]
        )

        normalized, changed = ensure_runtime_capture_contract(
            "View the existing venue from the current page.",
            "EXISTING_VALUE field=Venue name; value=Test venue 2; evidence=fresh list snapshot",
            plan,
        )

        self.assertFalse(changed)
        self.assertEqual(plan, normalized)

    def test_position_row_lookup_is_never_a_current_run_producer(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickMenuItem(action="click_menu_item", text="目标列表"),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch=PositionRowMatch(type="position", position=7),
                    actionSemantic="view-detail",
                ),
            ]
        )

        normalized, changed = ensure_runtime_capture_contract(
            "查看本次运行上下文并打开目标列表中的记录。",
            "The target is an existing fixed table position.",
            plan,
        )

        self.assertFalse(changed)
        self.assertEqual(plan, normalized)

    def test_fixed_row_is_preserved_when_a_later_consumer_is_dynamic(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickMenuItem(action="click_menu_item", text="提交"),
                ExpectAnyTextVisible(action="expect_any_text_visible", texts=["完成"]),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch=ColumnValueRowMatch(type="column-value", column="序号", value="7"),
                    actionSemantic="view-detail",
                ),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch=ColumnValueRowMatch(type="column-value", column="对象名称", value="新资源"),
                    actionSemantic="view-detail",
                ),
            ]
        )

        normalized, changed = ensure_runtime_capture_contract(
            "创建新资源后查看本次新建的同一对象，并保留对序号 7 的独立查看。",
            "The later object row consumes the current-run value.",
            plan,
        )

        self.assertTrue(changed)
        fixed_row = next(step for step in normalized.steps if isinstance(step, ClickTableRowAction) and step.row_match and step.row_match.column == "序号")
        dynamic_row = next(
            step
            for step in normalized.steps
            if isinstance(step, ClickTableRowAction)
            and step.row_match
            and step.row_match.value_from_context == "createdOrderNumber"
        )
        self.assertEqual("7", fixed_row.row_match.value)
        self.assertIsNone(fixed_row.row_match.value_from_context)
        self.assertEqual("createdOrderNumber", dynamic_row.row_match.value_from_context)

    def test_create_button_without_form_fields_is_supported_by_relationship_contract(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickMenuItem(action="click_menu_item", text="完成操作"),
                ExpectAnyTextVisible(action="expect_any_text_visible", texts=["完成"]),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch={
                        "type": "column-value",
                        "column": "对象名称",
                        "operator": "equals",
                        "value": "新对象",
                    },
                    actionSemantic="view-detail",
                ),
            ]
        )

        normalized, changed = ensure_runtime_capture_contract(
            "完成操作后查看本次新建的同一对象。",
            "",
            plan,
        )

        self.assertTrue(changed)
        self.assertEqual("capture_order_number", normalized.steps[1].action)

    def test_read_only_portal_navigation_does_not_create_runtime_capture(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickText(action="click_text", text="\u8fd0\u8425\u95e8\u6237"),
                ExpectAnyTextVisible(action="expect_any_text_visible", texts=["\u6295\u8bc9\u5efa\u8bae"]),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowText="\u5df2\u5904\u7406",
                    actionSemantic="view-detail",
                ),
            ]
        )

        normalized, changed = ensure_runtime_capture_contract(
            "\u672c\u6b21\u8fd0\u884c\u8fdb\u5165\u8fd0\u8425\u95e8\u6237\u5e76\u67e5\u770b\u5f53\u524d\u8bb0\u5f55",
            "The current record is read-only; no object is created in this run.",
            plan,
        )

        self.assertFalse(changed)
        self.assertEqual(plan, normalized)
        self.assertFalse(any(isinstance(step, CaptureOrderNumber) for step in normalized.steps))

    def test_context_consumer_without_a_producer_is_left_fail_closed(self) -> None:
        plan = ActionPlan(
            steps=[
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch={
                        "type": "business-key",
                        "column": "对象编号",
                        "operator": "equals",
                        "valueFromContext": "createdOrderNumber",
                    },
                    actionSemantic="view-detail",
                )
            ]
        )

        normalized, changed = ensure_runtime_capture_contract("查看当前对象", "", plan)

        self.assertFalse(changed)
        self.assertEqual(normalized, plan)

    def test_codegen_opens_evidence_window_before_runtime_producer(self) -> None:
        plan = ActionPlan(
            steps=[
                SelectOption(action="select_option", label="类型", option="新资源"),
                ClickMenuItem(action="click_menu_item", text="确认提交"),
                CaptureOrderNumber(
                    action="capture_order_number",
                    sourceType=RUNTIME_CAPTURE_SOURCE_TYPE,
                    sourceRef=RUNTIME_CAPTURE_SOURCE_REF,
                    evidenceRef=RUNTIME_CAPTURE_EVIDENCE_REF,
                ),
                ClickTableRowAction(
                    action="click_table_row_action",
                    rowMatch={
                        "type": "business-key",
                        "column": "对象编号",
                        "operator": "equals",
                        "valueFromContext": "createdOrderNumber",
                    },
                    actionSemantic="view-detail",
                ),
            ]
        )
        code = render_playwright_test(
            TestTask(
                instruction="查看本次创建的对象",
                initial_url="https://example.test",
                llm_provider="test",
                llm_model="test",
            ),
            plan,
        )

        self.assertIn("createRunContext(activePage)", code)
        self.assertLess(code.index("beginRunContextEvidenceWindow(runContext)"), code.index('clickMenuItem(activePage, "确认提交")'))
        self.assertIn("sourceRef: \"runtime-observed:current-run-create-response\"", code)
        self.assertIn("evidenceRef: \"runtime-observed:response-body-order-field\"", code)


if __name__ == "__main__":
    unittest.main()
