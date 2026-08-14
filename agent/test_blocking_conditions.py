from __future__ import annotations

import unittest

from agent.blocking_conditions import (
    blocking_condition_summary_zh,
    extract_unexpected_blocking_conditions,
)
from agent.failure_triage import triage_runner_failure
from agent.runner import _build_runner_report
from agent.schemas import RunnerResult


PASSWORD_RESET_CONTEXT = """
# Error details
Error: expect(locator).toBeVisible() failed

```yaml
- heading "欢迎使用" [level=2]
- dialog:
  - banner: 重置密码
  - alert:
    - text: 检测到您的密码长期未更新，为了您的账户安全，请及时更新密码
  - button "确定"
  - button "取消"
```

# Test source
const fallbackText = '重置密码';
"""


class BlockingConditionTests(unittest.TestCase):
    def test_forced_password_reset_is_classified_from_page_evidence(self) -> None:
        conditions = extract_unexpected_blocking_conditions("进入订单管理并查看订单详情", PASSWORD_RESET_CONTEXT)

        self.assertEqual(1, len(conditions))
        self.assertEqual("forced_password_reset", conditions[0]["category"])
        self.assertEqual("重置密码", conditions[0]["title"])
        self.assertIn("长期未更新", conditions[0]["message"])
        self.assertIn("主流程无法继续", blocking_condition_summary_zh(conditions[0]))

    def test_expected_password_reset_goal_is_not_reclassified(self) -> None:
        conditions = extract_unexpected_blocking_conditions("重置密码并验证新密码可以登录", PASSWORD_RESET_CONTEXT)
        self.assertEqual([], conditions)

    def test_generated_source_mention_alone_is_not_page_evidence(self) -> None:
        context = "# Test source\nconst title = '重置密码';\nconst message = '密码长期未更新，请及时更新密码';"
        self.assertEqual([], extract_unexpected_blocking_conditions("查看订单", context))

    def test_non_blocking_warning_text_is_not_promoted_to_blocker(self) -> None:
        context = "页面提示：服务异常，部分推荐内容加载失败，但订单管理按钮仍可操作。"
        self.assertEqual([], extract_unexpected_blocking_conditions("查看订单", context))

    def test_report_explains_blocker_instead_of_only_locator_failure(self) -> None:
        condition = extract_unexpected_blocking_conditions("查看订单", PASSWORD_RESET_CONTEXT)[0]
        summary = blocking_condition_summary_zh(condition)
        report = _build_runner_report(
            success=False,
            summary=summary,
            exit_code=1,
            instruction="查看订单",
            initial_url="https://example.test",
            case_id="case-blocker",
            blocking_conditions=[condition],
            error=summary,
        )

        self.assertIn("意外阻断条件", report)
        self.assertIn("重置密码", report)
        self.assertIn("长期未更新", report)
        self.assertIn("更换一个没有强制改密状态的测试账号", report)

    def test_triage_stops_healer_for_structured_blocker_summary(self) -> None:
        condition = extract_unexpected_blocking_conditions("查看订单", PASSWORD_RESET_CONTEXT)[0]
        summary = blocking_condition_summary_zh(condition)
        triage = triage_runner_failure(RunnerResult(success=False, summary=summary, steps=[summary]))

        self.assertEqual("auth_environment_blocker", triage.category)
        self.assertFalse(triage.healer_allowed)
        self.assertFalse(triage.should_rerun_planner)
        self.assertFalse(triage.should_rerun_generator)
        self.assertTrue(triage.is_environment_blocker)


if __name__ == "__main__":
    unittest.main()