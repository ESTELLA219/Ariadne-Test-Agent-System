from __future__ import annotations

import unittest
from unittest.mock import patch

from agent.service import (
    _instruction_with_runtime_auth_context,
    _skip_auto_generator_live_verify,
)


class AutoLoginPolicyTests(unittest.TestCase):
    def test_explicit_login_case_marks_platform_auth_required(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "TEST_AUTH_STRATEGY": "password_login",
                "TEST_USERNAME": "configured-user",
                "TEST_PASSWORD": "configured-secret",
                "TEST_CAPTCHA": "1",
            },
            clear=False,
        ):
            wrapped = _instruction_with_runtime_auth_context(
                "输入账号密码以及验证码登录测试平台，预期登录后出现门户选择。"
            )

        self.assertIn("platform_auth_required=required", wrapped)

    def test_public_case_keeps_platform_auth_conditional(self) -> None:
        with patch.dict(
            "os.environ",
            {
                "TEST_AUTH_STRATEGY": "password_login",
                "TEST_USERNAME": "configured-user",
                "TEST_PASSWORD": "configured-secret",
            },
            clear=False,
        ):
            wrapped = _instruction_with_runtime_auth_context("打开百度首页并确认页面可交互。")

        self.assertIn("platform_auth_required=conditional", wrapped)

    def test_configured_account_does_not_disable_public_page_live_verify(self) -> None:
        self.assertFalse(
            _skip_auto_generator_live_verify(
                "",
                "- expect_page_interactive\n- expect_url_contains: baidu.com",
                "Open Baidu and confirm it is interactive.",
                verified_login_path=False,
            )
        )

    def test_unverified_executable_login_skips_live_verify(self) -> None:
        self.assertTrue(
            _skip_auto_generator_live_verify(
                "",
                "- login_with_fields using TEST_USERNAME and TEST_PASSWORD",
                "Open the protected workbench.",
                verified_login_path=False,
            )
        )

    def test_verified_executable_login_allows_live_verify(self) -> None:
        self.assertFalse(
            _skip_auto_generator_live_verify(
                '{"steps":[{"action":"login_with_fields","usernameEnv":"TEST_USERNAME","passwordEnv":"TEST_PASSWORD"}]}',
                "- login_with_fields using TEST_USERNAME and TEST_PASSWORD",
                "Log in and open the protected workbench.",
                verified_login_path=True,
            )
        )


if __name__ == "__main__":
    unittest.main()
