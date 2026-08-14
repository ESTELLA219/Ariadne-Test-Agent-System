from __future__ import annotations

import json
import unittest

from agent.service import (
    _INTERNAL_AUTOMATION_MESSAGE,
    _append_public_failure_solutions,
    _public_platform_failure_message,
    _public_sut_defect_message,
    _sanitize_internal_contract_mapping,
)


class PlatformFailureMessageTests(unittest.TestCase):
    def test_reference_error_reports_generated_bundle_dependency_in_natural_language(self) -> None:
        message = _public_platform_failure_message(
            "ReferenceError: displayTextExactPattern is not defined\nPlaywright run failed."
        )

        self.assertIn("displayTextExactPattern is not defined", message)
        self.assertIn("平台单文件打包依赖", message)
        self.assertNotIn("未能确定具体控件", message)

    def test_explains_missing_visible_text_in_plain_chinese(self) -> None:
        message = _public_platform_failure_message(
            "测试未通过：Error: Expected page, dialog, drawer, or content panel to contain: 搜索"
        )

        self.assertIn("没有识别到预期内容“搜索”", message)
        self.assertNotIn("Error:", message)

    def test_explains_rejected_unbounded_rewrite(self) -> None:
        message = _public_platform_failure_message(
            healer_skip_reason="Unbounded local TypeScript rewrite is not allowed in P0-Final."
        )

        self.assertIn("超出安全范围", message)

    def test_unknown_fallback_keeps_error_and_adds_solution(self) -> None:
        message = _public_platform_failure_message()

        self.assertTrue(message.startswith("Agent 内部自动化未收敛，系统未发布未通过 Runner 验证的代码。"))
        self.assertIn("解决建议：", message)

    def test_unknown_runner_dossier_still_has_a_readable_headline(self) -> None:
        message = _public_platform_failure_message(
            "Runner success: False\nRunner error:\nError: browser context closed unexpectedly"
        )

        self.assertIn("browser context closed unexpectedly", message)
        self.assertIn("建议检查：", message)

    def test_describes_missing_button_and_actionable_checks(self) -> None:
        raw = (
            "Runner structured failure diagnostics:\n"
            + json.dumps(
                [
                    {
                        "failure_type": "LOCATOR_NOT_FOUND",
                        "failure_stage": "click_sidebar_item",
                        "message": "No candidate matched the semantic target.",
                        "semantic_target": {
                            "type": "sidebar-item",
                            "name": "投诉建议",
                            "scope": "sidebar",
                        },
                        "current_url": "https://example.test/#/workbench",
                        "page_title": "运营门户",
                    }
                ],
                ensure_ascii=False,
            )
        )

        message = _public_platform_failure_message(raw)

        self.assertIn("未找到要操作的控件“投诉建议”", message)
        self.assertIn("核对用例步骤/描述中的名称“投诉建议”", message)
        self.assertIn("网站版本或权限", message)
        self.assertNotIn("生成或验证未通过", message)

    def test_describes_expected_and_available_table_fields(self) -> None:
        raw = (
            "AGENT_RUNNER_DIAGNOSTIC:"
            + json.dumps(
                {
                    "failure_type": "TABLE_COLUMN_NOT_FOUND",
                    "failure_stage": "click_table_row_action_column",
                    "message": "Target table column(s) not found: 处理状态. Available visible columns: 序号, 投诉内容, 创建时间.",
                    "semantic_target": {"type": "table-row", "column": "处理状态"},
                },
                ensure_ascii=False,
            )
        )

        message = _public_platform_failure_message(raw)

        self.assertIn("未找到表格字段“处理状态”", message)
        self.assertIn("序号, 投诉内容, 创建时间", message)
        self.assertIn("核对用例描述中的字段名", message)

    def test_describes_postcondition_as_site_or_case_expectation_issue(self) -> None:
        raw = (
            "Error: Expected page, dialog, drawer, or content panel to contain: 处理结果\n"
            "Runner structured failure diagnostics:\n"
            + json.dumps(
                [
                    {
                        "failure_type": "POSTCONDITION_FAILED",
                        "failure_stage": "expectPageOrPanelContains",
                        "message": "Expected page content was not found.",
                        "current_url": "https://example.test/#/complaint",
                        "page_title": "投诉建议",
                    }
                ],
                ensure_ascii=False,
            )
        )

        message = _public_platform_failure_message(raw)

        self.assertIn("预期：页面出现“处理结果”", message)
        self.assertIn("实际：当前页面未找到该内容", message)
        self.assertIn("检查网站功能或返回数据", message)
        self.assertIn("检查用例步骤、预期文字", message)

    def test_describes_missing_existing_business_value_and_empty_value_exception(self) -> None:
        raw = (
            "AGENT_RUNNER_DIAGNOSTIC:"
            + json.dumps(
                {
                    "failure_type": "BUSINESS_CONTEXT_MISSING",
                    "failure_stage": "business_value_contract",
                    "message": "字段申请单编号没有可靠的已有值来源。",
                    "semantic_target": {
                        "type": "business-field",
                        "field": "申请单编号",
                        "requires_existing_value": True,
                    },
                },
                ensure_ascii=False,
            )
        )

        message = _public_platform_failure_message(raw)

        self.assertIn("页面中已存在的业务值", message)
        self.assertIn("环境变量、空字符串、固定行或猜测值", message)
        self.assertIn("留空/清空/输入空值", message)

    def test_describes_sut_expected_and_actual_values(self) -> None:
        message = _public_sut_defect_message(
            {
                "expected": ["投诉处理状态应为已处理"],
                "actual": "页面显示为处理中",
            }
        )

        self.assertIn("预期：投诉处理状态应为已处理", message)
        self.assertIn("实际：页面显示为处理中", message)
        self.assertIn("检查网站功能/接口返回", message)

    def test_case_definition_error_keeps_original_text_and_adds_case_fix(self) -> None:
        public = _sanitize_internal_contract_mapping(
            {
                "success": False,
                "terminal_status": "CASE_DEFINITION_VALIDATION_FAILED",
                "failure_category": "case_definition_validation_failed",
                "summary": _INTERNAL_AUTOMATION_MESSAGE,
                "failure_reason": _INTERNAL_AUTOMATION_MESSAGE,
                "semantic_contract_gaps": ["缺少业务点击动作"],
            }
        )

        self.assertTrue(public["failure_reason"].startswith(_INTERNAL_AUTOMATION_MESSAGE))
        self.assertIn("解决建议：", public["failure_reason"])
        self.assertIn("细化用例描述", public["failure_reason"])
        self.assertIn("步骤和预期为准", public["failure_reason"])

    def test_stage_errors_all_have_a_solution_without_exposing_credentials(self) -> None:
        failures = (
            ("Planner", "Unsupported LLM_PROVIDER: provider-x password=supersecret", "LLM_PROVIDER"),
            ("Generator", "Action DSL validation failed", "Action DSL"),
            ("Runner", "POSTCONDITION_FAILED", "详情页标题"),
            ("Healer", "IMMUTABLE_INTENT_MANIFEST_CONFLICT", "重新执行"),
            ("platform_readiness", "target_environment_http_error 502", "目标环境"),
        )
        for stage, error, expected_hint in failures:
            with self.subTest(stage=stage):
                public = _append_public_failure_solutions(
                    {
                        "success": False,
                        "failed_stage": stage,
                        "summary": error,
                        "failure_reason": error,
                    },
                    default_stage=stage,
                )
                self.assertIn("解决建议：", public["failure_reason"])
                self.assertIn(expected_hint, public["failure_reason"])
                self.assertNotIn("supersecret", public["failure_reason"])

    def test_passed_result_is_not_given_failure_advice(self) -> None:
        public = _append_public_failure_solutions(
            {"success": True, "terminal_status": "PASSED", "summary": "通过"}
        )

        self.assertEqual("通过", public["summary"])
        self.assertNotIn("解决建议：", public["summary"])


if __name__ == "__main__":
    unittest.main()
