import unittest
from unittest.mock import patch

from agent.capabilities import analyze_plan_capabilities


class CapabilityRegistryCaptchaTests(unittest.TestCase):
    def test_fixed_captcha_in_login_plan_is_not_blocked(self) -> None:
        plan = """
## 1. Test Goal
登录目标系统，验证码是 `1`。

## 4. Generator-Compatible Action Outline
- `login_with_fields`
  - 填写账号和密码。
  - 填写验证码：`1`
  - 点击“登录”。

## 7. Automation Capability Gaps
- 验证码属于潜在安全校验能力风险，但本次用户明确提供验证码固定值 `1`，且实际探索中使用该值成功进入后续流程。因此本用例可按普通登录字段填写处理。
- 若后续环境验证码不再接受固定值 `1`，则该登录步骤会变为 `captcha_mfa` 环境阻塞项，需要人工处理或测试环境关闭验证码。
"""

        analysis = analyze_plan_capabilities(plan)

        self.assertIn("auth_login", analysis["supported"])
        self.assertNotIn("captcha_mfa", analysis["environment_blockers"])

    def test_fixed_captcha_field_check_is_not_blocked(self) -> None:
        plan = """
## 1. Test Goal
打开目标URL，验证登录页面是否正常加载。输入固定验证码“1”，检查验证码输入框是否接受输入且无异常。

## 4. Generator-Compatible Action Outline
- `fill_field`
  - 验证码输入框填写固定验证码“1”。
- `expect_text_visible`
  - 断言页面没有异常提示。
"""

        analysis = analyze_plan_capabilities(plan)

        self.assertIn("field_fill", analysis["supported"])
        self.assertNotIn("captcha_mfa", analysis["environment_blockers"])

    def test_dynamic_security_challenge_is_blocked(self) -> None:
        plan = """
## 1. Test Goal
登录后需要完成短信验证码、MFA 或滑块验证，才能继续进入业务页面。

## 4. Generator-Compatible Action Outline
- 输入用户名和密码。
- 完成短信验证码。
"""

        analysis = analyze_plan_capabilities(plan)

        self.assertIn("captcha_mfa", analysis["environment_blockers"])

    def test_negative_mentions_of_unsupported_capabilities_are_not_blocked(self) -> None:
        plan = """
## 7. Automation Capability Gaps
- 未发现当前目标路径存在必须依赖上传、下载、拖拽、Canvas、Shadow DOM、复杂日期选择器或富文本编辑器的步骤。
"""

        analysis = analyze_plan_capabilities(plan)

        self.assertEqual([], analysis["unsupported"])
        self.assertEqual([], analysis["environment_blockers"])


    def test_speculative_canvas_shadow_risk_is_not_blocked(self) -> None:
        plan = """
## 7. Automation Capability Gaps
- If the portal selector is implemented through Canvas or Shadow DOM, extra support may be needed; this has not been observed and is not confirmed.
"""

        analysis = analyze_plan_capabilities(plan)

        self.assertNotIn("canvas_visual", analysis["unsupported"])
        self.assertNotIn("shadow_dom", analysis["unsupported"])

    def test_runtime_fixed_captcha_allows_image_captcha_field(self) -> None:
        plan = """
## 7. Automation Capability Gaps
- The login page shows a dynamic image captcha, but the test runtime provides a fixed test captcha value.
"""

        with patch.dict("os.environ", {"TEST_CAPTCHA": "1"}):
            analysis = analyze_plan_capabilities(plan)

        self.assertNotIn("captcha_mfa", analysis["environment_blockers"])

    def test_runtime_fixed_captcha_does_not_allow_sms_or_mfa(self) -> None:
        plan = """
## 7. Automation Capability Gaps
- Login requires SMS verification and MFA.
"""

        with patch.dict("os.environ", {"TEST_CAPTCHA": "1"}):
            analysis = analyze_plan_capabilities(plan)

        self.assertIn("captcha_mfa", analysis["environment_blockers"])

    def test_runtime_sms_code_allows_sms_verification(self) -> None:
        plan = """
## 7. Automation Capability Gaps
- Login requires SMS verification.
"""

        with patch.dict("os.environ", {"TEST_SMS_CODE": "123456"}):
            analysis = analyze_plan_capabilities(plan)

        self.assertNotIn("captcha_mfa", analysis["environment_blockers"])

    def test_sms_code_alone_does_not_allow_mfa(self) -> None:
        plan = """
## 7. Automation Capability Gaps
- Login requires SMS verification and MFA.
"""

        with patch.dict("os.environ", {"TEST_SMS_CODE": "123456"}):
            analysis = analyze_plan_capabilities(plan)

        self.assertIn("captcha_mfa", analysis["environment_blockers"])

    def test_allowed_security_challenges_do_not_block_sms_or_mfa(self) -> None:
        plan = """
## 4. Generator-Compatible Action Outline
- `login_with_fields`
  - 手机号：`13800138000`
  - 短信验证码：`123456`
  - MFA code: `654321`
"""

        analysis = analyze_plan_capabilities(plan, allow_security_challenges=True)

        self.assertNotIn("captcha_mfa", analysis["environment_blockers"])


if __name__ == "__main__":
    unittest.main()
