from __future__ import annotations

import unittest

from agent.runner import (
    _build_runner_report,
    _extract_page_warnings,
    normalize_generated_code_for_runner,
    target_http_failure_details,
)


class PageWarningPolicyTests(unittest.TestCase):
    WARNING_LINE = (
        '[AGENT_PAGE_WARNING] '
        '{"message":"页面出现非阻断性提示“服务异常”","url":"https://example.test/orders"}'
    )

    def test_warning_marker_is_reported_without_becoming_http_failure(self) -> None:
        warnings = _extract_page_warnings(self.WARNING_LINE)
        self.assertEqual(
            ["页面出现非阻断性提示“服务异常”（https://example.test/orders）"],
            warnings,
        )
        self.assertIsNone(target_http_failure_details(self.WARNING_LINE + " 502 Bad Gateway SafeLine"))

    def test_legacy_http_body_assertion_is_normalized_to_warning_observer(self) -> None:
        code = """import { test, expect } from '@playwright/test';
import { dismissObstructiveOverlays } from '../helpers';
test('legacy', async ({ page }) => {
  let activePage = page;
  await expect(activePage.locator('body')).not.toContainText(
    /502 Bad Gateway|503 Service Unavailable|504 Gateway Timeout|500 Internal Server Error|404 Not Found/i,
    { timeout: 10000 },
  );
});
"""
        normalized = normalize_generated_code_for_runner(code)
        self.assertIn("observePageWarnings", normalized)
        self.assertNotIn("not.toContainText", normalized)

    def test_pass_report_contains_non_blocking_warning_section(self) -> None:
        report = _build_runner_report(
            success=True,
            summary="测试通过",
            exit_code=0,
            instruction="打开订单管理",
            initial_url="https://example.test",
            case_id="case-warning",
            warnings=["页面出现非阻断性提示“加载失败”"],
        )
        self.assertIn("结论：测试通过", report)
        self.assertIn("非阻断性页面告警", report)
        self.assertIn("未单独导致测试中止", report)
        self.assertIn("加载失败", report)


if __name__ == "__main__":
    unittest.main()
